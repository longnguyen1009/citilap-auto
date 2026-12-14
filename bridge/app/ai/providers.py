"""
Cloud AI Multi-Provider Gateway, Provider Lock Circuit Breaker, Ready-Made Presets,
and Bot Tool Lead-In Stripper (adapted from Javis OS v0.709-v0.712.6, MIT License).

Supports:
- Google Gemini (OpenAI-compatible endpoint at generativelanguage.googleapis.com/v1beta/openai)
- OpenAI / ChatGPT (api.openai.com/v1)
- Anthropic / Claude (native /v1/messages adapter with tool-calling & usage normalization)
- OpenRouter, DeepSeek, xAI Grok, 9Router Local
- Custom OpenAI-Compatible & Claude-Compatible gateways with one-tap Javis OS presets
  (Kimi Code, GLM Coding Plan, Moonshot, MiniMax, Qwen, Mistral, Cerebras, Together, etc.)
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.connectors.secrets_store import decrypt_secret, encrypt_secret

ANTHROPIC_API_VERSION = "2023-06-01"
LEAD_IN_MAX = 280  # Javis OS turn_lead_in.py (#2255)

_shared_cloud_http_lock = threading.Lock()
_shared_cloud_http_client: httpx.Client | None = None


def get_shared_cloud_http_client() -> httpx.Client:
    """Thread-safe persistent keep-alive HTTP pool for Cloud AI multi-provider calls."""
    global _shared_cloud_http_client
    with _shared_cloud_http_lock:
        if _shared_cloud_http_client is None or _shared_cloud_http_client.is_closed:
            _shared_cloud_http_client = httpx.Client(
                timeout=settings.ai_timeout_seconds,
                limits=httpx.Limits(max_keepalive_connections=32, max_connections=128),
            )
        return _shared_cloud_http_client


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    name: str
    protocol: str  # "openai" | "anthropic"
    default_base_url: str
    default_classify_model: str
    default_select_model: str
    env_key_attr: str
    console_url: str
    supports_custom_base: bool = False


PROVIDER_CATALOG: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="gemini",
        name="Google Gemini",
        protocol="openai",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_classify_model="gemini-2.5-flash",
        default_select_model="gemini-2.5-pro",
        env_key_attr="gemini_api_key",
        console_url="https://aistudio.google.com/apikey",
    ),
    ProviderSpec(
        id="openai",
        name="OpenAI (ChatGPT)",
        protocol="openai",
        default_base_url="https://api.openai.com/v1",
        default_classify_model="gpt-4o-mini",
        default_select_model="gpt-4o",
        env_key_attr="openai_api_key",
        console_url="https://platform.openai.com/api-keys",
    ),
    ProviderSpec(
        id="claude",
        name="Anthropic (Claude)",
        protocol="anthropic",
        default_base_url="https://api.anthropic.com/v1",
        default_classify_model="claude-3-5-haiku-latest",
        default_select_model="claude-sonnet-4-20250514",
        env_key_attr="anthropic_api_key",
        console_url="https://console.anthropic.com/settings/keys",
    ),
    ProviderSpec(
        id="openrouter",
        name="OpenRouter",
        protocol="openai",
        default_base_url="https://openrouter.ai/api/v1",
        default_classify_model="google/gemini-2.5-flash",
        default_select_model="anthropic/claude-sonnet-4",
        env_key_attr="openrouter_api_key",
        console_url="https://openrouter.ai/keys",
    ),
    ProviderSpec(
        id="deepseek",
        name="DeepSeek",
        protocol="openai",
        default_base_url="https://api.deepseek.com/v1",
        default_classify_model="deepseek-chat",
        default_select_model="deepseek-chat",
        env_key_attr="deepseek_api_key",
        console_url="https://platform.deepseek.com/api_keys",
    ),
    ProviderSpec(
        id="grok",
        name="xAI Grok",
        protocol="openai",
        default_base_url="https://api.x.ai/v1",
        default_classify_model="grok-3-mini",
        default_select_model="grok-3",
        env_key_attr="xai_api_key",
        console_url="https://console.x.ai",
    ),
    ProviderSpec(
        id="9router",
        name="9Router Local",
        protocol="openai",
        default_base_url="http://127.0.0.1:20128/v1",
        default_classify_model="gemini-2.5-flash",
        default_select_model="gpt-4o-mini",
        env_key_attr="ninerouter_api_key",
        console_url="",
        supports_custom_base=True,
    ),
    ProviderSpec(
        id="openai_compat",
        name="OpenAI Compatible (Preset / Tuỳ chỉnh)",
        protocol="openai",
        default_base_url="",
        default_classify_model="",
        default_select_model="",
        env_key_attr="",
        console_url="",
        supports_custom_base=True,
    ),
    ProviderSpec(
        id="anthropic_compat",
        name="Claude Compatible (Preset / Tuỳ chỉnh)",
        protocol="anthropic",
        default_base_url="",
        default_classify_model="",
        default_select_model="",
        env_key_attr="",
        console_url="",
        supports_custom_base=True,
    ),
)

PROVIDER_BY_ID: dict[str, ProviderSpec] = {p.id: p for p in PROVIDER_CATALOG}

# Ready-made presets adapted from javis-os/server/provider_presets.py
PROVIDER_PRESETS: tuple[dict[str, Any], ...] = (
    # OpenAI Compatible
    {
        "id": "kimi-code",
        "card": "openai_compat",
        "name": "Kimi Code",
        "plan": True,
        "base": "https://api.kimi.com/coding/v1",
        "console": "https://www.kimi.com/code",
        "models": [],
    },
    {
        "id": "glm-coding",
        "card": "openai_compat",
        "name": "GLM Coding Plan (Z.ai)",
        "plan": True,
        "base": "https://api.z.ai/api/coding/paas/v4",
        "console": "https://z.ai",
        "models": [],
    },
    {
        "id": "moonshot",
        "card": "openai_compat",
        "name": "Moonshot Kimi API",
        "plan": False,
        "base": "https://api.moonshot.ai/v1",
        "console": "https://platform.moonshot.ai",
        "models": [],
    },
    {
        "id": "minimax",
        "card": "openai_compat",
        "name": "MiniMax",
        "plan": False,
        "base": "https://api.minimax.io/v1",
        "console": "https://platform.minimax.io",
        "models": [],
    },
    {
        "id": "qwen",
        "card": "openai_compat",
        "name": "Qwen (Alibaba Cloud)",
        "plan": False,
        "base": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "console": "https://modelstudio.console.alibabacloud.com",
        "models": [],
    },
    {
        "id": "mistral",
        "card": "openai_compat",
        "name": "Mistral",
        "plan": False,
        "base": "https://api.mistral.ai/v1",
        "console": "https://console.mistral.ai",
        "models": [],
    },
    {
        "id": "cerebras",
        "card": "openai_compat",
        "name": "Cerebras",
        "plan": False,
        "base": "https://api.cerebras.ai/v1",
        "console": "https://cloud.cerebras.ai",
        "models": [],
    },
    {
        "id": "together",
        "card": "openai_compat",
        "name": "Together AI",
        "plan": False,
        "base": "https://api.together.ai/v1",
        "console": "https://api.together.ai",
        "models": [],
    },
    {
        "id": "fireworks",
        "card": "openai_compat",
        "name": "Fireworks",
        "plan": False,
        "base": "https://api.fireworks.ai/inference/v1",
        "console": "https://fireworks.ai",
        "models": [],
    },
    {
        "id": "nvidia",
        "card": "openai_compat",
        "name": "NVIDIA NIM",
        "plan": False,
        "base": "https://integrate.api.nvidia.com/v1",
        "console": "https://build.nvidia.com",
        "models": [],
    },
    {
        "id": "huggingface",
        "card": "openai_compat",
        "name": "Hugging Face",
        "plan": False,
        "base": "https://router.huggingface.co/v1",
        "console": "https://huggingface.co/settings/tokens",
        "models": [],
    },
    {
        "id": "mimo",
        "card": "openai_compat",
        "name": "Xiaomi MiMo",
        "plan": False,
        "base": "https://api.xiaomimimo.com/v1",
        "console": "https://platform.xiaomimimo.com",
        "models": [],
    },
    # Claude Compatible
    {
        "id": "kimi-code-a",
        "card": "anthropic_compat",
        "name": "Kimi Code (Anthropic)",
        "plan": True,
        "base": "https://api.kimi.com/coding",
        "console": "https://www.kimi.com/code",
        "models": ["kimi-for-coding"],
    },
    {
        "id": "glm-coding-a",
        "card": "anthropic_compat",
        "name": "GLM Coding Plan (Anthropic)",
        "plan": True,
        "base": "https://api.z.ai/api/anthropic",
        "console": "https://z.ai",
        "models": [],
    },
    {
        "id": "minimax-a",
        "card": "anthropic_compat",
        "name": "MiniMax (Anthropic)",
        "plan": False,
        "base": "https://api.minimax.io/anthropic",
        "console": "https://platform.minimax.io",
        "models": [],
    },
)


def _normalize_base_url(base: str, protocol: str) -> str:
    clean = str(base or "").strip().rstrip("/")
    if not clean:
        return ""
    for suffix in ("/chat/completions", "/messages"):
        if clean.endswith(suffix):
            clean = clean[: -len(suffix)].rstrip("/")
    if protocol == "anthropic" and clean.endswith("/v1"):
        clean = clean[:-3].rstrip("/")
    return clean


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


# ==================== Provider Lock Circuit Breaker (Javis OS 0.709.0 / 0.709.1) ====================

_LOCK_PHRASES = (
    "disabled in this account",
    "violation of terms of service",
    "terms of service",
    "account has been suspended",
    "account has been disabled",
    "account is deactivated",
    "organization has been disabled",
    "invalid_api_key",
    "invalid api key",
    "authentication_error",
    "permission_error",
)
_QUOTA_PHRASES = (
    "insufficient_quota",
    "exceeded your current quota",
    "credit balance is too low",
    "quota exceeded",
    "billing_not_active",
)


class ProviderCircuitBreaker:
    """
    Trips a provider card when the provider's own HTTP/error envelope reports a locked/disabled
    account, invalid credentials, or exhausted quota — never from assistant reply text.
    Persisted under `<connectors_state_dir>/ai_provider_breakers.json`.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def _state_path(self) -> Path:
        base = Path(settings.connectors_state_dir)
        base.mkdir(parents=True, exist_ok=True)
        return base / "ai_provider_breakers.json"

    def _load(self) -> dict[str, dict[str, Any]]:
        path = self._state_path()
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        path = self._state_path()
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def is_tripped(self, provider_id: str) -> bool:
        with self._lock:
            state = self._load()
            entry = state.get(provider_id)
            return bool(isinstance(entry, dict) and entry.get("tripped"))

    def get_state(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return self._load()

    def maybe_trip_from_http_error(
        self,
        provider_id: str,
        *,
        status_code: int,
        error_text: str,
    ) -> dict[str, Any] | None:
        """
        Inspect an HTTP/provider error envelope (NEVER assistant message text) and trip the
        breaker if the account is locked/disabled, key invalid, or billing/quota exhausted.
        """
        low = str(error_text or "").lower()
        reason_kind: str | None = None
        if status_code in (401, 403):
            reason_kind = "account_locked_or_auth"
        elif any(tok in low for tok in _LOCK_PHRASES):
            reason_kind = "account_locked_or_auth"
        elif status_code == 429 and any(tok in low for tok in _QUOTA_PHRASES):
            reason_kind = "quota_exhausted"
        elif any(tok in low for tok in _QUOTA_PHRASES):
            reason_kind = "quota_exhausted"

        if reason_kind is None:
            return None

        entry = {
            "tripped": True,
            "kind": reason_kind,
            "http_status": int(status_code),
            "reason": str(error_text or f"HTTP {status_code}")[:240],
            "tripped_at": int(time.time()),
        }
        with self._lock:
            state = self._load()
            state[provider_id] = entry
            self._save(state)
        return entry

    def reset(self, provider_id: str) -> bool:
        with self._lock:
            state = self._load()
            existed = provider_id in state
            state.pop(provider_id, None)
            self._save(state)
            return existed

    def reset_all(self) -> None:
        with self._lock:
            path = self._state_path()
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    self._save({})


PROVIDER_BREAKER = ProviderCircuitBreaker()


def get_breaker_state() -> dict[str, dict[str, Any]]:
    return PROVIDER_BREAKER.get_state()


def reset_provider_breaker(provider_id: str) -> bool:
    return PROVIDER_BREAKER.reset(provider_id)


def reset_all_breakers() -> None:
    PROVIDER_BREAKER.reset_all()


# ==================== Config Store (Encrypted at Rest) ====================

_store_lock = threading.Lock()


def _config_path() -> Path:
    base = Path(settings.connectors_state_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base / "ai_providers.json"


def _default_provider_entry(spec: ProviderSpec) -> dict[str, Any]:
    env_key = str(getattr(settings, spec.env_key_attr, "") or "").strip() if spec.env_key_attr else ""
    base_url = settings.ninerouter_base_url if spec.id == "9router" else spec.default_base_url
    cls_model = settings.ninerouter_classify_model if spec.id == "9router" else spec.default_classify_model
    sel_model = settings.ninerouter_select_model if spec.id == "9router" else spec.default_select_model
    return {
        "id": spec.id,
        "name": spec.name,
        "protocol": spec.protocol,
        "enabled": bool(env_key) if spec.id != "9router" else bool(env_key and env_key != "internal_9router_key"),
        "base_url": _normalize_base_url(base_url, spec.protocol),
        "classify_model": cls_model,
        "select_model": sel_model,
        "api_key": env_key,
        "has_key": bool(env_key),
        "console_url": spec.console_url,
    }


def _read_raw_store() -> dict[str, Any]:
    path = _config_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_raw_store(payload: dict[str, Any]) -> None:
    path = _config_path()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def get_provider_order() -> list[str]:
    with _store_lock:
        raw = _read_raw_store()
    raw_order = raw.get("order")
    if isinstance(raw_order, list) and raw_order:
        items = [str(x).strip() for x in raw_order if str(x).strip() in PROVIDER_BY_ID]
    else:
        items = [
            x.strip()
            for x in str(settings.ai_provider_order or "").split(",")
            if x.strip() in PROVIDER_BY_ID
        ]
    for spec in PROVIDER_CATALOG:
        if spec.id not in items:
            items.append(spec.id)
    return items


def load_cloud_providers(*, include_secrets: bool = False) -> list[dict[str, Any]]:
    with _store_lock:
        raw = _read_raw_store()
    raw_providers = raw.get("providers")
    stored_map: dict[str, Any] = raw_providers if isinstance(raw_providers, dict) else {}
    breakers = PROVIDER_BREAKER.get_state()
    order = get_provider_order()
    rows: list[dict[str, Any]] = []

    for pid in order:
        spec = PROVIDER_BY_ID[pid]
        entry = _default_provider_entry(spec)
        raw_saved = stored_map.get(pid)
        saved: dict[str, Any] | None = raw_saved if isinstance(raw_saved, dict) else None
        if saved is not None:
            saved_key = decrypt_secret(str(saved.get("api_key_enc") or "")).strip()
            if saved_key:
                entry["api_key"] = saved_key
                entry["has_key"] = True
            if isinstance(saved.get("enabled"), bool):
                entry["enabled"] = saved["enabled"]
            elif entry["has_key"]:
                entry["enabled"] = True
            if str(saved.get("base_url") or "").strip():
                entry["base_url"] = _normalize_base_url(str(saved["base_url"]), spec.protocol)
            if str(saved.get("classify_model") or "").strip():
                entry["classify_model"] = str(saved["classify_model"]).strip()
            if str(saved.get("select_model") or "").strip():
                entry["select_model"] = str(saved["select_model"]).strip()

        if not include_secrets:
            entry["api_key"] = ""
        br = breakers.get(pid)
        entry["breaker"] = br if isinstance(br, dict) and br.get("tripped") else None
        rows.append(entry)
    return rows


def save_cloud_providers_config(
    *,
    providers_updates: dict[str, dict[str, Any]],
    order: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Save Cloud AI provider settings (encrypting API keys via secrets_store)."""
    with _store_lock:
        raw = _read_raw_store()
        raw_stored = raw.get("providers")
        stored_map: dict[str, Any] = raw_stored if isinstance(raw_stored, dict) else {}
        new_map: dict[str, Any] = dict(stored_map)

        for pid, upd in providers_updates.items():
            if pid not in PROVIDER_BY_ID or not isinstance(upd, dict):
                continue
            spec = PROVIDER_BY_ID[pid]
            raw_prev = new_map.get(pid)
            prev: dict[str, Any] = raw_prev if isinstance(raw_prev, dict) else {}
            prev_key = decrypt_secret(str(prev.get("api_key_enc") or "")).strip()
            if not prev_key and spec.env_key_attr:
                prev_key = str(getattr(settings, spec.env_key_attr, "") or "").strip()

            new_key = str(upd.get("api_key") or "").strip()
            clear_key = bool(upd.get("clear_key"))
            final_key = "" if clear_key else (new_key or prev_key)

            raw_base = str(upd.get("base_url") or prev.get("base_url") or spec.default_base_url).strip()
            norm_base = _normalize_base_url(raw_base, spec.protocol)
            if norm_base and not _is_valid_http_url(norm_base):
                norm_base = _normalize_base_url(spec.default_base_url, spec.protocol)

            cls_model = str(
                upd.get("classify_model") or prev.get("classify_model") or spec.default_classify_model
            ).strip()
            sel_model = str(
                upd.get("select_model") or prev.get("select_model") or spec.default_select_model
            ).strip()
            enabled_val = upd.get("enabled")
            enabled = bool(enabled_val) if isinstance(enabled_val, bool) else bool(final_key)

            new_map[pid] = {
                "enabled": enabled and bool(final_key) and bool(norm_base),
                "base_url": norm_base,
                "classify_model": cls_model,
                "select_model": sel_model,
                "api_key_enc": encrypt_secret(final_key) if final_key else "",
            }

        final_order: list[str]
        if order:
            final_order = [p for p in order if p in PROVIDER_BY_ID]
            for spec in PROVIDER_CATALOG:
                if spec.id not in final_order:
                    final_order.append(spec.id)
        else:
            existing_ord = raw.get("order")
            final_order = (
                [p for p in existing_ord if p in PROVIDER_BY_ID]
                if isinstance(existing_ord, list)
                else get_provider_order()
            )

        _write_raw_store({"order": final_order, "providers": new_map})

    # If owner updated a key, clear any stale breaker for that provider
    for pid, upd in providers_updates.items():
        if isinstance(upd, dict) and (str(upd.get("api_key") or "").strip() or upd.get("clear_key")):
            PROVIDER_BREAKER.reset(pid)

    return load_cloud_providers(include_secrets=False)


def has_any_configured_cloud_provider() -> bool:
    for row in load_cloud_providers(include_secrets=True):
        if row["enabled"] and row["api_key"] and row["base_url"]:
            return True
    return False


# ==================== Anthropic <-> OpenAI Translation ====================


def _openai_tools_to_anthropic(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        raw_fn = t.get("function")
        fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else t
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "description": str(fn.get("description") or "").strip(),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return out


def _openai_messages_to_anthropic(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    system_parts: list[str] = []
    anth_msgs: list[dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        content = m.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                system_parts.append(content.strip())
            continue
        if role == "tool":
            anth_msgs.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": str(m.get("tool_call_id") or f"toolu_{uuid.uuid4().hex[:8]}"),
                            "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                        }
                    ],
                }
            )
            continue
        if role == "assistant" and isinstance(m.get("tool_calls"), list):
            blocks: list[dict[str, Any]] = []
            if isinstance(content, str) and content.strip():
                blocks.append({"type": "text", "text": content})
            for tc in m["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                raw_fn = tc.get("function")
                fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                raw_args = fn.get("arguments")
                try:
                    parsed_input = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    parsed_input = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:8]}"),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_input if isinstance(parsed_input, dict) else {},
                    }
                )
            anth_msgs.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            continue

        mapped_role = "assistant" if role == "assistant" else "user"
        text_val = content if isinstance(content, str) else json.dumps(content or "", ensure_ascii=False)
        anth_msgs.append({"role": mapped_role, "content": text_val})
    return "\n\n".join(system_parts), anth_msgs


def _anthropic_response_to_openai(data: dict[str, Any], *, model_name: str) -> dict[str, Any]:
    raw_blocks = data.get("content")
    blocks: list[Any] = raw_blocks if isinstance(raw_blocks, list) else []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "")
        if btype == "text":
            txt = str(blk.get("text") or "")
            if txt:
                text_parts.append(txt)
        elif btype == "tool_use":
            tool_calls.append(
                {
                    "id": str(blk.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                    "type": "function",
                    "function": {
                        "name": str(blk.get("name") or ""),
                        "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                    },
                }
            )
    raw_usage = data.get("usage")
    usage_raw: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    raw_in_tok = int(usage_raw.get("input_tokens") or 0)
    cache_read_tok = int(usage_raw.get("cache_read_input_tokens") or 0)
    cache_create_tok = int(usage_raw.get("cache_creation_input_tokens") or 0)
    in_tok = raw_in_tok + cache_read_tok + cache_create_tok
    out_tok = int(usage_raw.get("output_tokens") or 0)
    msg_obj: dict[str, Any] = {
        "role": "assistant",
        "content": "\n".join(text_parts),
    }
    if tool_calls:
        msg_obj["tool_calls"] = tool_calls
    return {
        "id": str(data.get("id") or f"msg_{uuid.uuid4().hex[:10]}"),
        "model": str(data.get("model") or model_name),
        "choices": [{"index": 0, "message": msg_obj, "finish_reason": str(data.get("stop_reason") or "stop")}],
        "usage": {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "prompt_tokens_details": {"cached_tokens": usage_raw.get("cache_read_input_tokens")},
        } if all(type(usage_raw.get(key)) is int for key in ("input_tokens", "output_tokens")) else {},
    }


def extract_cached_tokens_from_usage(usage: Any) -> int | None:
    """Unknown is distinct from a reported cache miss."""
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            val = details.get("cached_tokens")
            if type(val) is int and val >= 0:
                return val
    for key in ("cached_tokens", "prompt_cache_hit_tokens", "cache_read_input_tokens",
                "cached_content_token_count", "cachedContentTokenCount"):
        val = usage.get(key)
        if type(val) is int and val >= 0:
            return val
    return None


def select_sticky_candidates_for_conversation(
    candidates: list[Any],
    conversation_key: str | None = None,
    *,
    enabled: bool = True,
) -> list[Any]:
    """Rendezvous hashing keeps unaffected conversations stable when a slot is added or removed."""
    if not enabled or not conversation_key or len(candidates) < 2:
        return list(candidates)

    def score(candidate: Any) -> bytes:
        name = candidate["id"] if isinstance(candidate, dict) else candidate
        return hashlib.sha256(f"{conversation_key}\0{name}".encode()).digest()

    return sorted(candidates, key=score, reverse=True)


def _call_anthropic_messages(
    client: httpx.Client,
    *,
    base_url: str,
    api_key: str,
    model_name: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    temperature: float = 0.1,
    max_tokens: int = 2048,
    timeout: httpx.Timeout | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    system_text, anth_msgs = _openai_messages_to_anthropic(messages)
    body: dict[str, Any] = {
        "model": model_name,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": anth_msgs or [{"role": "user", "content": "Hello"}],
    }
    if system_text:
        if len(system_text) >= 1024:
            body["system"] = [
                {
                    "type": "text",
                    "text": system_text,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        else:
            body["system"] = system_text
    anth_tools = _openai_tools_to_anthropic(tools)
    if anth_tools:
        body["tools"] = anth_tools
        if tool_choice == "auto":
            body["tool_choice"] = {"type": "auto"}
        elif tool_choice == "required":
            body["tool_choice"] = {"type": "any"}

    url = f"{_normalize_base_url(base_url, 'anthropic')}/v1/messages"
    resp = client.post(
        url,
        headers={
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "Content-Type": "application/json",
        },
        timeout=timeout or client.timeout,
        json=body,
    )
    if resp.status_code != 200:
        return resp.status_code, None, resp.text[:400]
    raw = resp.json()
    if not isinstance(raw, dict):
        return 502, None, "ANTHROPIC_INVALID_ENVELOPE"
    return 200, _anthropic_response_to_openai(raw, model_name=model_name), ""


def _call_openai_compat(
    client: httpx.Client,
    *,
    base_url: str,
    api_key: str,
    model_name: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    response_format: dict[str, Any] | None = None,
    temperature: float = 0.1,
    max_tokens: int | None = None,
    timeout: httpx.Timeout | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    body: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        body["max_tokens"] = int(max_tokens)
    if tools:
        body["tools"] = tools
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
    if response_format is not None and not tools:
        body["response_format"] = response_format

    url = f"{_normalize_base_url(base_url, 'openai')}/chat/completions"
    resp = client.post(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        timeout=timeout or client.timeout,
        json=body,
    )
    if resp.status_code != 200:
        return resp.status_code, None, resp.text[:400]
    raw = resp.json()
    if not isinstance(raw, dict) or not isinstance(raw.get("choices"), list):
        return 502, None, "OPENAI_INVALID_ENVELOPE"
    return 200, raw, ""


def call_cloud_chat_completion(
    messages: list[dict[str, Any]],
    *,
    role: str = "select",  # "classify" | "select"
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    response_format: dict[str, Any] | None = None,
    temperature: float = 0.1,
    max_tokens: int | None = None,
    preferred_provider: str | None = None,
    conversation_key: str | None = None,
    deadline: float | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    """
    Execute a chat completion across configured Cloud AI providers in priority order
    (or sticky conversation-sharded order when `conversation_key` is supplied and sticky routing is on),
    skipping tripped lock-breakers and falling back automatically on failure.
    Returns `(ok, openai_normalized_response, meta)`.
    """
    providers = [
        p
        for p in load_cloud_providers(include_secrets=True)
        if p["enabled"] and p["api_key"] and p["base_url"]
    ]
    providers = select_sticky_candidates_for_conversation(
        providers, conversation_key, enabled=settings.ai_sticky_conversation_routing,
    )
    if preferred_provider:
        providers.sort(key=lambda p: p["id"] != preferred_provider)

    if not providers:
        return False, None, {"error": "CLOUD_AI_NO_PROVIDERS_CONFIGURED", "attempts": []}

    client = http_client or get_shared_cloud_http_client()
    attempts: list[dict[str, Any]] = []
    last_error = "CLOUD_AI_ALL_FAILED"

    for p in providers:
        timeout = None
        if deadline is not None:
            remaining = min(settings.ai_chat_timeout_seconds, deadline - time.monotonic())
            if remaining <= 0:
                last_error = "CLOUD_AI_TIMEOUT"
                break
            timeout = httpx.Timeout(remaining, connect=min(5.0, remaining))
        pid = str(p["id"])
        if PROVIDER_BREAKER.is_tripped(pid):
            attempts.append({"provider": pid, "status": "skipped_breaker"})
            continue

        model_name = (
            str(p.get("classify_model") or "").strip()
            if role == "classify"
            else str(p.get("select_model") or "").strip()
        )
        if not model_name:
            model_name = str(p.get("select_model") or p.get("classify_model") or "").strip()
        if not model_name:
            attempts.append({"provider": pid, "status": "skipped_no_model"})
            continue

        att: dict[str, Any] = {
            "provider": pid,
            "protocol": p["protocol"],
            "model": model_name,
            "status": "unknown",
            "http_status": None,
            "usage_status": "unknown",
            "tokens_in": None,
            "tokens_out": None,
        }
        attempts.append(att)

        try:
            if p["protocol"] == "anthropic":
                status_code, data, err_txt = _call_anthropic_messages(
                    client,
                    base_url=str(p["base_url"]),
                    api_key=str(p["api_key"]),
                    model_name=model_name,
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    temperature=temperature,
                    max_tokens=max_tokens or 2048,
                    timeout=timeout,
                )
            else:
                status_code, data, err_txt = _call_openai_compat(
                    client,
                    base_url=str(p["base_url"]),
                    api_key=str(p["api_key"]),
                    model_name=model_name,
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=timeout,
                )
        except httpx.TimeoutException:
            att["status"] = "request_timeout"
            last_error = f"{pid.upper()}_TIMEOUT"
            continue
        except Exception as exc:
            att["status"] = "request_error"
            last_error = f"{pid.upper()}_REQUEST_ERROR:{type(exc).__name__}"
            continue

        att["http_status"] = status_code
        if status_code != 200 or data is None:
            att["status"] = "http_error"
            last_error = f"{pid.upper()}_HTTP_{status_code}"
            tripped = PROVIDER_BREAKER.maybe_trip_from_http_error(
                pid,
                status_code=status_code,
                error_text=err_txt,
            )
            if tripped is not None:
                att["breaker_tripped"] = True
            continue

        raw_usage = data.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        t_in = usage.get("prompt_tokens")
        t_out = usage.get("completion_tokens")
        if type(t_in) is int and type(t_out) is int and min(t_in, t_out) >= 0:
            att["usage_status"] = "known"
            att["tokens_in"] = t_in
            att["tokens_out"] = t_out
            att["cached_tokens"] = extract_cached_tokens_from_usage(usage)
        att["status"] = "succeeded"
        return True, data, {
            "provider": pid,
            "model": model_name,
            "attempts": attempts,
        }

    return False, None, {"error": last_error, "attempts": attempts}


def test_cloud_provider(
    provider_id: str,
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Verify connectivity & credentials for one Cloud AI provider without mutating business state."""
    target = next((p for p in load_cloud_providers(include_secrets=True) if p["id"] == provider_id), None)
    if target is None:
        return {"ok": False, "error": f"Nhà cung cấp không tồn tại: {provider_id}"}
    if PROVIDER_BREAKER.is_tripped(provider_id):
        return {"ok": False, "error": "Thẻ provider đang tạm ngắt do lỗi khóa/hạn mức — hãy bấm Mở lại thẻ trước."}
    if not target["api_key"] or not target["base_url"]:
        return {"ok": False, "error": f"Chưa nhập API Key hoặc Base URL cho {target['name']}."}

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=10.0)
    try:
        if target["protocol"] == "anthropic":
            url = f"{_normalize_base_url(target['base_url'], 'anthropic')}/v1/models"
            resp = client.get(
                url,
                headers={
                    "x-api-key": str(target["api_key"]),
                    "anthropic-version": ANTHROPIC_API_VERSION,
                },
            )
            if resp.status_code == 404:
                # Some Anthropic-compatible proxies only expose /v1/messages
                code, _data, err = _call_anthropic_messages(
                    client,
                    base_url=str(target["base_url"]),
                    api_key=str(target["api_key"]),
                    model_name=str(target.get("classify_model") or target.get("select_model") or "claude-3-5-haiku-latest"),
                    messages=[{"role": "user", "content": "ping"}],
                    max_tokens=8,
                )
                if code == 200:
                    return {"ok": True, "provider": provider_id, "models_count": 1, "detail": f"{target['name']} hoạt động bình thường."}
                PROVIDER_BREAKER.maybe_trip_from_http_error(provider_id, status_code=code, error_text=err)
                return {"ok": False, "error": f"{target['name']} trả về HTTP {code}: {err[:160]}"}
        else:
            url = f"{_normalize_base_url(target['base_url'], 'openai')}/models"
            resp = client.get(url, headers={"Authorization": f"Bearer {target['api_key']}"})

        if resp.status_code == 200:
            body = resp.json() if resp.content else {}
            models = body.get("data") if isinstance(body, dict) else []
            cnt = len(models) if isinstance(models, list) else 0
            return {
                "ok": True,
                "provider": provider_id,
                "models_count": cnt,
                "detail": f"Kết nối {target['name']} thành công — {cnt} model sẵn sàng.",
            }
        PROVIDER_BREAKER.maybe_trip_from_http_error(
            provider_id,
            status_code=resp.status_code,
            error_text=resp.text[:300],
        )
        return {"ok": False, "error": f"{target['name']} trả về HTTP {resp.status_code}: {resp.text[:160]}"}
    except Exception as exc:
        return {"ok": False, "error": f"Không thể kết nối {target['name']}: {type(exc).__name__}"}
    finally:
        if owns_client:
            client.close()


# ==================== Bot Tool Lead-In Stripper (Javis OS 0.712.5 #2255) ====================


class TurnText:
    """One turn's text in arrival order, cut at every tool call (from Javis OS server/turn_lead_in.py)."""

    def __init__(self) -> None:
        self._parts: list[dict[str, Any]] = []
        self._new = True

    def add(self, piece: str) -> None:
        if not piece:
            return
        if self._new:
            self._parts.append({"text": "", "before_step": False})
            self._new = False
        self._parts[-1]["text"] += piece

    def step(self) -> None:
        for p in self._parts:
            p["before_step"] = True
        self._new = True

    def whole(self) -> str:
        return "".join(str(p["text"]) for p in self._parts)

    def answer(self, final: str | None = None) -> str:
        """Return customer-facing answer with short pre-tool lead-ins stripped."""
        keep = [
            p
            for p in self._parts
            if not (p["before_step"] and len(str(p["text"]).strip()) <= LEAD_IN_MAX)
        ]
        clean = "".join(str(p["text"]) for p in keep).strip()
        if len(keep) == len(self._parts) or not clean:
            return self.whole() if final is None else final
        if final is None:
            return clean
        shown = self.whole().strip()
        if final.startswith(shown):
            return clean + final[len(shown) :]
        return final


def strip_bot_lead_in(parts_before_tools: list[str], final_answer: str) -> str:
    """Convenience helper to drop short pre-tool filler lines (e.g. 'Để em kiểm tra kho...') from customer replies."""
    turn = TurnText()
    for part in parts_before_tools:
        if part:
            turn.add(part)
            turn.step()
    if final_answer:
        turn.add(final_answer)
    return turn.answer()
