"""Hard Eligibility Filter, PII Redaction, 9Router & Dify Workflow Stateless Client (02-workflows.md & 06-ai-and-chat-learning.md)."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter, CatalogItem, CatalogStatus
from app.config import settings
from app.content.guardrail import (
    ContentTemplate,
    extract_verified_customer_budget_vnd,
    get_allowed_template_ids,
)
from app.core.models import AuditLog, DiscoveredPost, DiscoveredPostStatus, FacebookGroup, utcnow

# PII Redaction Patterns (06-ai-and-chat-learning.md §1.1 & §3)
PHONE_REGEX = re.compile(r"\b(?:\+?84|0)(?:3|5|7|8|9)\d{8}\b")
BANK_ACCT_REGEX = re.compile(r"\b\d{9,16}\b")
ADDRESS_REGEX = re.compile(
    r"(?:số\s+\d+\s+đường|ngõ\s+\d+|phường\s+[A-ZÀ-Ỹa-zà-ỹ]+|quận\s+[A-ZÀ-Ỹa-zà-ỹ0-9]+)",
    re.IGNORECASE,
)


def _approved_image(session, account_id, conversation_id, customer_text):
    """Only an explicitly approved, exact inbound image may leave the local cache."""
    allowed = settings.ai_approved_inbound_images
    if not allowed or session.info.get("trial_task") or "/api/media/inbound/" not in customer_text:
        return None
    import base64
    import io

    from PIL import Image

    from app.autosale.inbox_pro import resolve_cached_inbound_image_path
    from app.core.models import Message

    with Session(session.get_bind()) as reader:
        msg = reader.query(Message).filter_by(account_id=account_id, conversation_id=conversation_id).order_by(
            Message.created_at.desc(), Message.id.desc()).first()
        if (not msg or msg.sender_origin != "CUSTOMER" or msg.channel_type != "FANPAGE"
                or msg.id not in allowed or msg.content_text.strip() != customer_text.strip()):
            return None
        digest = allowed[msg.id]
    files = re.findall(r"/api/media/inbound/(inb_[a-f0-9]{16}\.[a-z]+)\)", customer_text)
    if len(files) != 1 or customer_text.count("đính kèm") != 1:
        return None
    try:
        path, _ = resolve_cached_inbound_image_path(files[0])
        with path.open("rb") as stream:
            raw = stream.read(8_000_001)
        if len(raw) > 8_000_000 or hashlib.sha256(raw).hexdigest() != digest:
            return None
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as img:
            if img.width * img.height > 16_000_000 or getattr(img, "is_animated", False):
                return None
            img.thumbnail((1024, 1024))
            out = io.BytesIO()
            img.convert("RGB").save(out, format="JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def redact_pii(text: str) -> str:
    """Replace phone numbers, bank accounts, and explicit street addresses with [PHONE], [BANK], [ADDRESS]."""
    if not text:
        return ""
    # Signed Messenger CDN links must never enter prompts or learned examples.
    text = re.sub(r"\[(?:Ảnh|Video|Âm thanh|Tệp) đính kèm[^\]\n]*\](?:\([^\n]*\))?",
                  "[Tệp đính kèm chưa đọc được]", text)
    res = PHONE_REGEX.sub("[PHONE]", text)
    res = ADDRESS_REGEX.sub("[ADDRESS]", res)
    res = BANK_ACCT_REGEX.sub("[BANK]", res)
    return res


COMPETITOR_SELL_KEYWORDS = (
    "em sẵn kho",
    "bên mình xả kho",
    "xả lỗ",
    "cần bán gấp laptop",
    "pass lại chiếc",
    "bán lại máy",
    "cần ra đi em",
    "góc pass",
    "thanh lý cửa hàng",
    "nhận thu mua laptop",
    "thu mua xác laptop",
    "sửa bản lề",
    "ép kính màn hình",
    "shop em về hàng",
    "sẵn hàng tại shop",
    "báo giá sỉ",
    "tuyển cộng tác viên",
    "tuyển ctv bán laptop",
    "tuyển nhân viên sale",
)

BUYER_INTENT_KEYWORDS = (
    "cần tìm",
    "cần mua",
    "cần gấp",
    "cần 1",
    "cần một",
    "cần con",
    "cần máy",
    "cần laptop",
    "cần chiếc",
    "cần em",
    "tìm mua",
    "tìm máy",
    "tìm laptop",
    "tìm 1",
    "tìm con",
    "tìm chiếc",
    "đang tìm",
    "kiếm máy",
    "kiếm laptop",
    "kiếm con",
    "muốn mua",
    "hỏi mua",
    "mua máy",
    "mua laptop",
    "nên mua",
    "lấy ngay",
    "lấy luôn",
    "bác nào có",
    "ai có",
    "shop nào có",
    "cửa hàng nào có",
    "bên nào có",
    "anh em nào có",
    "ae nào có",
    "tư vấn",
    "nhờ tư vấn",
    "xin gợi ý",
    "xin giá",
    "báo giá em",
    "ib giá",
    "tầm giá",
    "tầm",
    "tài chính",
    "ngân sách",
    "loanh quanh",
    "học",
    "sinh viên",
    "kế toán",
    "văn phòng",
    "code",
    "đồ họa",
    "gaming",
)


_RANK_USE_CASE_BOOSTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("kế toán", "ke toan", "excel", "phím số"), ("15.6", "15,6", "16", "latitude 35", "inspiron", "thinkpad e15", "thinkpad l15", "thinkbook 15", "thinkbook 16")),
    (("đồ họa", "do hoa", "autocad", "render", "premiere", "kiến trúc"), ("rtx", "quadro", "t1000", "t2000", "a2000", "precision", "zbook", "legion", "16gb", "32gb")),
    (("văn phòng", "van phong", "mỏng nhẹ", "sinh viên", "pin trâu"), ("thinkpad", "latitude", "xps", "zenbook", "elitebook", "surface", "macbook")),
    (("gaming", "chơi game", "valorant", "lol", "cs2"), ("rtx", "gtx", "legion", "nitro", "victus", "tuf", "loq", "rog", "katana")),
    (("code", "lập trình", "cntt", "docker"), ("thinkpad", "16gb", "32gb", "i7", "ryzen 7", "r7", "macbook")),
)


def _rank_catalog_for_customer_text(
    customer_text: str,
    catalog_items: list[CatalogItem],
) -> list[CatalogItem]:
    """
    Local ranking for offline selectors and manual catalog suggestions:
    1. Exact model/SKU/spec token matches (`R9000P`, `T14`, `Legion`, `i7`, `16GB`).
    2. Vietnamese use-case synonym matches (`kế toán` -> numpad/15.6", `đồ họa` -> RTX/workstation, etc.).
    3. Verified budget proximity (`extract_verified_customer_budget_vnd`, prioritizing within ±20% of budget).
    """
    if not customer_text or not catalog_items:
        return list(catalog_items)
    low_cust = customer_text.lower()
    budget_vnd = extract_verified_customer_budget_vnd(customer_text)
    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]{2,}", low_cust)
        if tok not in {"em", "anh", "chi", "can", "gap", "mua", "tim", "may", "laptop", "chiec", "mau", "trang", "den", "nay", "hom", "ngay", "lay", "gia", "tam", "cho", "hoi", "voi", "nha", "nhe", "hn", "hcm", "sg"}
    ]

    active_use_boosts: list[tuple[str, ...]] = [
        spec_hints
        for cust_triggers, spec_hints in _RANK_USE_CASE_BOOSTS
        if any(tr in low_cust for tr in cust_triggers)
    ]
    if not tokens and not active_use_boosts and not budget_vnd:
        return list(catalog_items)

    def _score_item(it: CatalogItem) -> tuple[int, int]:
        hay = f"{it.model_name} {it.specs_summary} {it.sku}".lower()
        hay_tokens = set(re.findall(r"[a-z0-9]{2,}", hay))
        score = 0
        for tok in tokens:
            is_model_or_num = any(c.isdigit() for c in tok)
            if tok in hay_tokens:
                score += 12 if is_model_or_num else 5
            elif tok in hay:
                score += 5 if is_model_or_num else 2
        for spec_hints in active_use_boosts:
            if any(sh in hay for sh in spec_hints):
                score += 4
        budget_dist = 0
        if budget_vnd and budget_vnd > 0 and it.price_vnd > 0:
            diff_ratio = abs(it.price_vnd - budget_vnd) / float(budget_vnd)
            if diff_ratio <= 0.15:
                score += 6
            elif diff_ratio <= 0.28:
                score += 3
            elif it.price_vnd > budget_vnd * 1.45:
                score -= 4
            budget_dist = abs(int(it.price_vnd) - int(budget_vnd))
        return (-score, budget_dist)

    return sorted(catalog_items, key=_score_item)


@dataclass
class HardFilterDecision:
    eligible: bool
    status: str  # ELIGIBLE | SKIPPED_COMPETITOR_OR_SPAM | SKIPPED_GROUP_DISABLED | SKIPPED_ALREADY_SEEN | UNCERTAIN_ID | SKIPPED_OLD_OR_HOT
    reason: str


def evaluate_hard_eligibility_filter(
    session: Session,
    *,
    group: FacebookGroup,
    fb_post_id: str | None,
    content_text: str,
    post_age_hours: float | None = None,
    existing_sales_comments_count: int = 0,
    bypass_keyword_filter: bool = False,
) -> HardFilterDecision:
    """
    02-workflows.md §1.1 & §1.2 (R2-08):
    4 mandatory hard conditions before scoring:
    1. Right type of buyer/advice post (skipped when `bypass_keyword_filter=True` so AI decides).
    2. Group allows commenting (`group.allow_comment == True`).
    3. Never interacted before (`fb_post_id` not in `discovered_posts` with COMMENTED/SHADOW_LOGGED/NEW).
    4. Stable post identifier: if `fb_post_id` is missing or unstable -> `UNCERTAIN_ID`, NEVER auto-comment.
    """
    if not group.allow_comment:
        return HardFilterDecision(
            eligible=False,
            status="SKIPPED_GROUP_DISABLED",
            reason="Group has allow_comment=False",
        )

    # Rule #4: Stable fb_post_id required
    if not fb_post_id or not fb_post_id.strip() or fb_post_id.startswith("temp_"):
        return HardFilterDecision(
            eligible=False,
            status=DiscoveredPostStatus.UNCERTAIN_ID.value,
            reason="Missing or unstable fb_post_id -> manual review required",
        )

    # Rule #3: Not already interacted
    existing = (
        session.query(DiscoveredPost)
        .filter(DiscoveredPost.fb_post_id == fb_post_id)
        .first()
    )
    if existing is not None:
        return HardFilterDecision(
            eligible=False,
            status="SKIPPED_ALREADY_SEEN",
            reason=f"Post {fb_post_id} already recorded with status={existing.status}",
        )

    # Rule #1: Keyword pre-filter only used in offline heuristic mode; when AI decides, bypass completely
    if not bypass_keyword_filter:
        lower_txt = content_text.lower()
        for kw in COMPETITOR_SELL_KEYWORDS:
            if kw in lower_txt:
                return HardFilterDecision(
                    eligible=False,
                    status="SKIPPED_COMPETITOR_OR_SPAM",
                    reason=f"Matched competitor/selling keyword '{kw}'",
                )

        has_buyer_kw = any(kw in lower_txt for kw in BUYER_INTENT_KEYWORDS)
        if not has_buyer_kw:
            return HardFilterDecision(
                eligible=False,
                status="SKIPPED_COMPETITOR_OR_SPAM",
                reason="No buyer/advice intent keyword detected",
            )

    # Decision Table rule (IMP-06/S3): post > 6h old (or unknown age None) with > 15 sales comments -> skip
    if (post_age_hours is None or post_age_hours > 6.0) and existing_sales_comments_count > 15:
        age_label = "unknown-age" if post_age_hours is None else f"{post_age_hours}h old"
        return HardFilterDecision(
            eligible=False,
            status="SKIPPED_OLD_OR_HOT",
            reason=f"Post is {age_label} with {existing_sales_comments_count} existing comments",
        )

    return HardFilterDecision(
        eligible=True,
        status="ELIGIBLE",
        reason="Passed all 4 Hard Eligibility conditions",
    )


SUPPORTED_AI_PROVIDER_MODES = ("direct_9router", "cloud_ai", "dify_workflow", "heuristic_fallback")


def is_live_ai_enabled(mode: str | None = None) -> bool:
    m = (settings.ai_provider_mode if mode is None else mode) or ""
    return m.strip() in ("direct_9router", "cloud_ai")
FORBIDDEN_AI_FREE_TEXT_KEYS = (
    "reply_text",
    "free_text",
    "custom_intro",
    "custom_outro",
    "extra_claims",
)


class _AISelectorOutput(BaseModel):
    # ponytail: `intent` allowlist currently permits only the documented `BUY_LAPTOP` intent
    # (06-ai-and-chat-learning.md §1.2). Upgrade path: widen to a shared ratified Intent StrEnum
    # once additional intents are explicitly documented and handled by pipeline consumers.
    model_config = ConfigDict(strict=True, extra="forbid")

    intent: Literal["BUY_LAPTOP"]
    lead_score: Annotated[int, Field(ge=0, le=100)]
    recommended_skus: Annotated[list[str], Field(min_length=1)]
    intro_template_id: str
    outro_template_id: str
    customer_budget_vnd: Annotated[int, Field(ge=0)] | None
    need_handoff: bool
    handoff_reason: str | None

    @field_validator("intro_template_id", "outro_template_id")
    @classmethod
    def _non_empty_template_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("template_id must be non-empty")
        return value

    @field_validator("recommended_skus")
    @classmethod
    def _non_empty_skus(cls, value: list[str]) -> list[str]:
        if any(not sku.strip() for sku in value):
            raise ValueError("SKU entries must be non-empty")
        return value


def validate_ai_selector_output(
    payload: Any,
    *,
    sellable_skus: set[str] | None = None,
    allowed_templates: dict[str, ContentTemplate] | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Strict non-coercing schema + optional dynamic domain validator for AI selector output."""
    if not isinstance(payload, dict):
        return False, None, "AI_OUTPUT_NOT_OBJECT"
    for key in FORBIDDEN_AI_FREE_TEXT_KEYS:
        if key in payload:
            return False, None, f"AI_OUTPUT_FORBIDDEN_FREE_TEXT:{key}"
    try:
        validated = _AISelectorOutput.model_validate(payload).model_dump()
    except ValidationError:
        return False, None, "AI_OUTPUT_INVALID_SCHEMA"

    if allowed_templates is not None:
        intro_tpl = allowed_templates.get(validated["intro_template_id"])
        if intro_tpl is None or intro_tpl.slot_type != "INTRO":
            return False, None, "AI_OUTPUT_INVALID_INTRO_TEMPLATE"
        outro_tpl = allowed_templates.get(validated["outro_template_id"])
        if outro_tpl is None or outro_tpl.slot_type != "OUTRO":
            return False, None, "AI_OUTPUT_INVALID_OUTRO_TEMPLATE"

    if sellable_skus is not None:
        if any(sku not in sellable_skus for sku in validated["recommended_skus"]):
            return False, None, "AI_OUTPUT_UNKNOWN_OR_UNSELLABLE_SKU"

    return True, validated, "OK"


def _parse_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _extract_9router_usage(payload: Any) -> tuple[int | None, int | None]:
    if not isinstance(payload, dict):
        return None, None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, None
    t_in = _parse_non_negative_int(usage.get("prompt_tokens"))
    t_out = _parse_non_negative_int(usage.get("completion_tokens"))
    return (t_in, t_out) if (t_in is not None and t_out is not None) else (None, None)


def _extract_cached_tokens(payload: Any) -> int | None:
    if not isinstance(payload, dict):
        return None
    from app.ai.providers import extract_cached_tokens_from_usage

    return extract_cached_tokens_from_usage(payload.get("usage"))


def _extract_dify_usage(payload: Any) -> tuple[int | None, int | None]:
    """Extract real Dify `metadata.usage` in/out integer tokens; never split `total_tokens`."""
    if not isinstance(payload, dict):
        return None, None
    usage: Any = None
    top_meta = payload.get("metadata")
    if isinstance(top_meta, dict) and isinstance(top_meta.get("usage"), dict):
        usage = top_meta.get("usage")
    else:
        data = payload.get("data")
        if isinstance(data, dict):
            data_meta = data.get("metadata")
            if isinstance(data_meta, dict) and isinstance(data_meta.get("usage"), dict):
                usage = data_meta.get("usage")
    if not isinstance(usage, dict):
        return None, None
    raw_in = usage["prompt_tokens"] if "prompt_tokens" in usage else usage.get("input_tokens")
    raw_out = usage["completion_tokens"] if "completion_tokens" in usage else usage.get("output_tokens")
    t_in = _parse_non_negative_int(raw_in)
    t_out = _parse_non_negative_int(raw_out)
    return (t_in, t_out) if (t_in is not None and t_out is not None) else (None, None)


def _aggregate_attempt_usage(
    attempts: list[dict[str, Any]],
    *,
    billable: bool,
) -> tuple[str, bool, int, int, int]:
    """Return `(usage_status, usage_complete, known_in, known_out, missing_attempts)`."""
    if not billable:
        return "non_billable", True, 0, 0, 0
    if not attempts:
        return "unknown", False, 0, 0, 1

    known_in = 0
    known_out = 0
    missing_count = 0
    for att in attempts:
        a_in = _parse_non_negative_int(att.get("tokens_in")) if att.get("usage_status") == "known" else None
        a_out = _parse_non_negative_int(att.get("tokens_out")) if att.get("usage_status") == "known" else None
        if a_in is not None and a_out is not None:
            known_in += a_in
            known_out += a_out
        else:
            missing_count += 1

    if missing_count == 0:
        return "known", True, known_in, known_out, 0
    return "unknown", False, known_in, known_out, missing_count


def _strip_json_code_fence(raw_text: str) -> str:
    txt = raw_text.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*\n?", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\n?```\s*$", "", txt)
    return txt.strip()


def _unique_chat_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate choices or sources instead of silently keeping the last one."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate chat field")
    return fields


def resolve_9router_models_for_conversation(
    entity_id: str | None = None,
    *,
    preferred_model: str | None = None,
) -> list[str]:
    """Use only configured routes. Model names are aliases, never credentials."""
    from app.ai.providers import select_sticky_candidates_for_conversation

    pool = list(dict.fromkeys(m.strip() for m in settings.ninerouter_model_pool.split(",") if m.strip()))
    models = select_sticky_candidates_for_conversation(
        pool or [settings.ninerouter_select_model.strip()], entity_id,
        enabled=settings.ai_sticky_conversation_routing,
    )
    fallback = settings.ninerouter_fallback_model.strip()
    if fallback and fallback not in models:
        models.append(fallback)
    if preferred_model in models:
        models.sort(key=lambda m: m != preferred_model)
    return [m for m in models if m]


def _safe_result_code(ok: bool, info: str) -> str:
    if ok:
        return "SUCCEEDED"
    if info.startswith("NINEROUTER_ALL_ATTEMPTS_FAILED:"):
        parts = info.split(":", 2)
        return parts[1] if len(parts) > 1 else "NINEROUTER_ALL_ATTEMPTS_FAILED"
    return info.split(":", 1)[0]


def parse_dify_workflow_envelope(
    http_status: int,
    payload: Any,
    *,
    sellable_skus: set[str] | None = None,
    allowed_templates: dict[str, ContentTemplate] | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """
    06-ai-and-chat-learning.md §1.2 & §1.3 (R3-05, R4-02):
    Fail-closed parser & strict schema validator for Dify `/v1/workflows/run` response envelope.
    """
    if http_status != 200:
        return False, None, f"DIFY_HTTP_ERROR:{http_status}"
    if not isinstance(payload, dict):
        return False, None, "DIFY_INVALID_ENVELOPE"

    data = payload.get("data")
    if not isinstance(data, dict):
        return False, None, "DIFY_MISSING_DATA_ENVELOPE"

    status = data.get("status")
    if status != "succeeded":
        err = data.get("error") or "unknown_error"
        return False, None, f"DIFY_WORKFLOW_FAILED:{status}:{err}"

    outputs = data.get("outputs")
    if not isinstance(outputs, dict) or "result_json" not in outputs:
        return False, None, "DIFY_MISSING_RESULT_JSON"

    raw_result = outputs["result_json"]
    if isinstance(raw_result, str):
        try:
            parsed: Any = json.loads(raw_result)
        except Exception as exc:
            return False, None, f"DIFY_INVALID_JSON:{exc}"
    elif isinstance(raw_result, dict):
        parsed = raw_result
    else:
        return False, None, "DIFY_RESULT_NOT_OBJECT"

    if not isinstance(parsed, dict):
        return False, None, "DIFY_RESULT_NOT_OBJECT"

    valid, validated, reason = validate_ai_selector_output(
        parsed,
        sellable_skus=sellable_skus,
        allowed_templates=allowed_templates,
    )
    if not valid or validated is None:
        return False, None, reason

    raw_run_id = payload.get("workflow_run_id")
    run_id = raw_run_id.strip() if isinstance(raw_run_id, str) and raw_run_id.strip() else "wfr_unknown"
    return True, validated, run_id


_chat_slots = threading.Condition()
_active_chat_requests = 0


@contextmanager
def _chat_request_slot(deadline: float) -> Iterator[bool]:
    """Share the configured live request budget across background drafts, auto replies and manual suggestions."""
    global _active_chat_requests
    with _chat_slots:
        admitted = _chat_slots.wait_for(
            lambda: _active_chat_requests < settings.ai_parallel_conversations_max,
            timeout=max(0, deadline - time.monotonic()),
        )
        if admitted:
            _active_chat_requests += 1
    try:
        yield admitted
    finally:
        if admitted:
            with _chat_slots:
                _active_chat_requests -= 1
                _chat_slots.notify()


_shared_9r_http_lock = threading.Lock()
_retry_after: dict[tuple[str, str], tuple[float, int]] = {}
_shared_9r_http_client: httpx.Client | None = None


def _get_shared_9r_http_client() -> httpx.Client:
    """Thread-safe persistent keep-alive HTTP client pool for 9Router / Dify calls."""
    global _shared_9r_http_client
    with _shared_9r_http_lock:
        if _shared_9r_http_client is None or _shared_9r_http_client.is_closed:
            _shared_9r_http_client = httpx.Client(
                timeout=settings.ai_timeout_seconds,
                limits=httpx.Limits(max_keepalive_connections=32, max_connections=128),
            )
        return _shared_9r_http_client


class StatelessAIOrchestrator:
    """
    Implements the exact contract of 06-ai-and-chat-learning.md §1.1 & §1.2.
    Supports:
    - `dify_workflow`: Calls Dify `POST /v1/workflows/run` stateless API (fail-closed).
    - `direct_9router`: Calls 9Router (`127.0.0.1:20128/v1/chat/completions`) using
      `settings.ai_timeout_seconds` (25s default) and at most 1 model fallback (T1/D-09),
      failing closed on provider errors (never silently falling back to local heuristic).
    - `heuristic_fallback`: Explicit offline/test-only local deterministic selector.
    """

    def __init__(
        self,
        mode: str | None = None,
        http_transport: httpx.BaseTransport | None = None,
    ):
        self.mode = settings.ai_provider_mode if mode is None else mode
        self.http_transport = http_transport
        self.retry_delay = 0.0

    def _make_http_client(self) -> httpx.Client:
        if self.http_transport is not None or settings.offline_test_mode:
            return httpx.Client(timeout=settings.ai_timeout_seconds, transport=self.http_transport)
        return _get_shared_9r_http_client()

    @contextmanager
    def _borrow_http_client(self) -> Iterator[httpx.Client]:
        client = self._make_http_client()
        try:
            yield client
        finally:
            if client is not _shared_9r_http_client:
                client.close()

    def build_workflow_request(
        self,
        *,
        account_id: str,
        entity_id: str,
        task_type: str,
        persona_id: str,
        policy_version: str,
        allowed_template_ids: list[str],
        post_or_messages: list[str] | str,
        catalog_items: list[CatalogItem],
        customer_memory: dict[str, Any] | None = None,
        kb_examples: list[dict[str, Any]] | None = None,
        second_brain_context: str = "",
        skip_catalog_prefilter: bool = False,
    ) -> dict[str, Any]:
        """06-ai-and-chat-learning.md §1.1 Request Contract (with PII redaction + Second Brain grounding)."""
        if isinstance(post_or_messages, str):
            redacted_msgs = [redact_pii(post_or_messages)]
            query_text = post_or_messages
        else:
            redacted_msgs = [redact_pii(m) for m in post_or_messages[-10:]]
            query_text = " ".join(post_or_messages[-3:])

        ordered_items = (
            list(catalog_items)
            if skip_catalog_prefilter
            else _rank_catalog_for_customer_text(query_text, catalog_items)[:8]
        )
        catalog_snap = [
            {
                "sku": it.sku,
                "model_name": it.model_name,
                "specs": it.specs_summary,
                "price_vnd": it.price_vnd,
                "warranty_note": it.warranty_note,
                "battery_test": it.battery_test,
            }
            for it in ordered_items
        ]

        inputs: dict[str, Any] = {
            "task_type": task_type,
            "persona_id": persona_id,
            "policy_version": policy_version,
            "allowed_template_ids": allowed_template_ids,
            "post_or_messages_json": json.dumps(redacted_msgs, ensure_ascii=False),
            "catalog_snapshot_json": json.dumps(catalog_snap, ensure_ascii=False),
            "customer_memory_json": json.dumps(customer_memory or {}, ensure_ascii=False),
        }
        if second_brain_context and second_brain_context.strip():
            inputs["second_brain_context"] = second_brain_context.strip()[:4500]
        if kb_examples:
            sanitized_kb = [
                {
                    "category": str(ex.get("category") or "GENERAL")[:40],
                    "persona_id": str(ex.get("persona_id") or "ALL")[:40],
                    "customer_question": strip_historical_prices(
                        redact_pii(str(ex.get("customer_question") or ""))
                    )[:300],
                    "sale_answer": strip_historical_prices(
                        redact_pii(str(ex.get("sale_answer") or ""))
                    )[:300],
                }
                for ex in kb_examples[:3]
                if isinstance(ex, dict)
            ]
            if sanitized_kb:
                inputs["kb_style_examples_json"] = json.dumps(sanitized_kb, ensure_ascii=False)

        return {
            "response_mode": "blocking",
            "user": f"citilap:{account_id}:{entity_id}",
            "inputs": inputs,
        }

    def run_deterministic_selector(
        self,
        *,
        persona_id: str,
        allowed_templates: dict[str, ContentTemplate],
        customer_text: str,
        catalog_items: list[CatalogItem],
    ) -> dict[str, Any]:
        """
        Deterministic structured selector matching the exact 06-ai-and-chat-learning.md §1.2 schema.
        Used for offline unit/integration tests and fallback when 9Router/Dify is not running.
        """
        budget_vnd = extract_verified_customer_budget_vnd(customer_text)
        lower_txt = customer_text.lower()

        # Score calculation
        score = 72
        if budget_vnd:
            score += 12
        if any(k in lower_txt for k in ("kế toán", "sinh viên", "văn phòng", "đồ họa", "gaming", "code", "latitude", "thinkpad")):
            score += 8
        score = min(score, 96)

        # Pick best matching CON_HANG SKU (model token match first, then need/budget)
        matching = _rank_catalog_for_customer_text(customer_text, catalog_items)
        if "phím số" in lower_txt or "kế toán" in lower_txt:
            numpad = [it for it in matching if "phím số" in it.specs_summary.lower() or "15.6" in it.specs_summary.lower()]
            if numpad:
                matching = numpad
        elif "đồ họa" in lower_txt:
            gfx = [it for it in matching if "quadro" in it.specs_summary.lower() or "rtx" in it.specs_summary.lower()]
            if gfx:
                matching = gfx
        elif "gaming" in lower_txt:
            gam = [it for it in matching if "rtx" in it.specs_summary.lower() or "gaming" in it.model_name.lower()]
            if gam:
                matching = gam

        if budget_vnd:
            matching.sort(key=lambda it: abs(it.price_vnd - budget_vnd))

        wants_multiple = any(
            k in lower_txt
            for k in ("so sánh", "vài mẫu", "2 mẫu", "hai mẫu", "phân vân", "gợi ý mấy", "các mẫu")
        )
        chosen_items = matching[:2] if (wants_multiple and len(matching) >= 2) else matching[:1]
        rec_skus = [it.sku for it in chosen_items]

        # Pick intro template with situational Sales Intelligence (prefer persona-specific over ALL when tied)
        intros = sorted(
            [t for t in allowed_templates.values() if t.slot_type == "INTRO"],
            key=lambda t: (0 if t.persona_id == persona_id else 1, t.id),
        )
        outros = sorted(
            [t for t in allowed_templates.values() if t.slot_type == "OUTRO"],
            key=lambda t: (0 if t.persona_id == persona_id else 1, t.id),
        )

        def _pick_intro_by_tag(tag_name: str) -> str:
            hits = [t for t in intros if t.need_tag == tag_name]
            return hits[0].id if hits else ""

        chosen_intro_id = ""
        if budget_vnd:
            chosen_intro_id = _pick_intro_by_tag("budget_match")
        if not chosen_intro_id:
            if any(k in lower_txt for k in ("hơi đắt", "giá cao", "mắc quá", "chát", "rẻ hơn")):
                chosen_intro_id = _pick_intro_by_tag("objection_price")
            elif any(k in lower_txt for k in ("trả góp", "thẻ tín dụng", "góp hàng tháng")):
                chosen_intro_id = _pick_intro_by_tag("installment")
            elif any(k in lower_txt for k in ("địa chỉ", "qua shop", "ghé shop", "xem trực tiếp", "showroom")):
                chosen_intro_id = _pick_intro_by_tag("showroom_visit")
            elif any(k in lower_txt for k in ("ở tỉnh", "ship tỉnh", "đồng kiểm", "gửi bưu điện")):
                chosen_intro_id = _pick_intro_by_tag("cod_shipping")
            elif any(k in lower_txt for k in ("lập trình", "cntt", "code", "docker", "it")):
                chosen_intro_id = _pick_intro_by_tag("coding")
            elif any(k in lower_txt for k in ("đồ họa", "gaming", "autocad", "revit", "premiere", "render")):
                chosen_intro_id = _pick_intro_by_tag("graphics_gaming")
            elif "kế toán" in lower_txt or "sinh viên" in lower_txt:
                chosen_intro_id = _pick_intro_by_tag("student")
        if not chosen_intro_id and intros:
            gen_intros = [t for t in intros if t.need_tag == "general"]
            chosen_intro_id = (gen_intros[0] if gen_intros else intros[0]).id

        # Pick outro template respecting battery_test presence across ALL recommended SKUs
        chosen_outro_id = ""
        all_battery_tested = bool(chosen_items) and all(bool(it.battery_test) for it in chosen_items)
        if all_battery_tested:
            tested_outros = [t for t in outros if t.need_tag == "battery_tested"]
            if tested_outros:
                chosen_outro_id = tested_outros[0].id
        if not chosen_outro_id:
            untested_outros = [t for t in outros if t.need_tag == "battery_untested"]
            if untested_outros:
                chosen_outro_id = untested_outros[0].id
            elif outros:
                chosen_outro_id = outros[0].id

        need_handoff = any(
            k in lower_txt for k in ("chốt đơn", "ship cod", "bớt thêm", "giảm giá sâu", "lỗi bảo hành")
        )
        handoff_reason = "CUSTOMER_CLOSING_OR_NEGOTIATING" if need_handoff else None

        result_obj = {
            "intent": "BUY_LAPTOP",
            "lead_score": score,
            "recommended_skus": rec_skus,
            "intro_template_id": chosen_intro_id,
            "outro_template_id": chosen_outro_id,
            "customer_budget_vnd": budget_vnd,
            "need_handoff": need_handoff,
            "handoff_reason": handoff_reason,
        }

        return {
            "workflow_run_id": f"wfr_{uuid.uuid4().hex[:10]}",
            "task_id": f"ai_task_{uuid.uuid4().hex[:8]}",
            "data": {
                "status": "succeeded",
                "error": None,
                "outputs": {
                    "result_json": json.dumps(result_obj, ensure_ascii=False),
                },
            },
        }

    def classify_posts_batch_with_ai(
        self,
        session: Session,
        *,
        account_id: str,
        posts: list[dict[str, Any]],
        http_client: httpx.Client | None = None,
    ) -> dict[str, dict[str, Any]]:
        """
        Send a list of scanned Facebook Group posts to 9Router AI in one batch call so AI decides
        which posts are genuine laptop-buying requests (zero keyword-list dependency).
        Returns `{post_id: {"is_buyer": bool, "intent": str, "lead_score": int, "reason": str}}`.
        """
        if not posts or settings.ai_provider_mode not in ("direct_9router", "cloud_ai"):
            return {}

        use_cloud = settings.ai_provider_mode == "cloud_ai"
        decisions: dict[str, dict[str, Any]] = {}
        chunk_size = 20
        url = f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {settings.ninerouter_api_key}",
            "Content-Type": "application/json",
        }
        system_prompt = (
            "Bạn là chuyên gia phân loại khách hàng mua laptop cho cửa hàng CitiLap.\n"
            "Nhiệm vụ: Đọc DANH SÁCH bài viết/bình luận từ Group Facebook và quyết định TỪNG bài xem người đăng "
            "có đang CẦN MUA / TÌM MUA / CẦN GẤP / HỎI TƯ VẤN MUA laptop hay không.\n"
            "Quy tắc:\n"
            "- is_buyer = true: người đăng muốn mua máy, cần tìm máy, cần gấp 1 mẫu cụ thể (VD: R9000P, Legion, ThinkPad, Macbook...), hỏi tư vấn chọn máy theo ngân sách/nhu cầu, hỏi shop nào có hàng.\n"
            "- is_buyer = false: bài rao bán máy, pass máy, thanh lý, quảng cáo của shop khác, tuyển dụng, hỏi sửa lỗi kỹ thuật không mua máy, hoặc spam.\n"
            "BẮT BUỘC chỉ trả về 1 JSON hợp lệ duy nhất dạng:\n"
            '{"results": [{"id": "<id>", "is_buyer": true, "intent": "BUY_LAPTOP", "lead_score": 88, "reason": "<lý do ngắn tiếng Việt <= 60 ký tự>"}]}'
        )

        def _run_chunks(client: httpx.Client) -> None:
            for start in range(0, len(posts), chunk_size):
                chunk = posts[start : start + chunk_size]
                sanitized_list = [
                    {
                        "id": str(item.get("id") or ""),
                        "text": redact_pii(str(item.get("text") or ""))[:600],
                    }
                    for item in chunk
                    if item.get("id") and str(item.get("text") or "").strip()
                ]
                if not sanitized_list:
                    continue

                t0 = time.perf_counter()
                parsed_results: list[dict[str, Any]] | None = None
                used_model = settings.ninerouter_classify_model
                tokens_in = None
                tokens_out = None
                cached_tok: int | None = None
                last_err: str | None = None

                if use_cloud:
                    from app.ai.providers import call_cloud_chat_completion, extract_cached_tokens_from_usage

                    ok_c, data_c, meta_c = call_cloud_chat_completion(
                        [
                            {"role": "system", "content": system_prompt},
                            {
                                "role": "user",
                                "content": json.dumps({"posts": sanitized_list}, ensure_ascii=False),
                            },
                        ],
                        role="classify",
                        temperature=0.1,
                        http_client=client,
                    )
                    used_model = str(meta_c.get("model") or meta_c.get("provider") or "cloud_ai")
                    if ok_c and isinstance(data_c, dict):
                        usage = data_c.get("usage") or {}
                        tokens_in = usage.get("prompt_tokens")
                        tokens_out = usage.get("completion_tokens")
                        cached_tok = extract_cached_tokens_from_usage(usage)
                        raw_content = (
                            (data_c.get("choices") or [{}])[0]
                            .get("message", {})
                            .get("content", "")
                        )
                        if isinstance(raw_content, str):
                            try:
                                obj = json.loads(_strip_json_code_fence(raw_content))
                                if isinstance(obj, dict) and isinstance(obj.get("results"), list):
                                    parsed_results = obj["results"]
                                elif isinstance(obj, list):
                                    parsed_results = obj
                                else:
                                    last_err = "INVALID_BATCH_JSON"
                            except Exception as exc:
                                last_err = f"{type(exc).__name__}: {exc}"
                    else:
                        last_err = str(meta_c.get("error") or "CLOUD_AI_BATCH_FAILED")
                else:
                    for model_name in (settings.ninerouter_classify_model, settings.ninerouter_fallback_model):
                        if not model_name:
                            continue
                        used_model = model_name
                        try:
                            resp = client.post(
                                url,
                                headers=headers,
                                json={
                                    "model": model_name,
                                    "temperature": 0.1,
                                    "messages": [
                                        {"role": "system", "content": system_prompt},
                                        {
                                            "role": "user",
                                            "content": json.dumps({"posts": sanitized_list}, ensure_ascii=False),
                                        },
                                    ],
                                },
                            )
                            if resp.status_code >= 400:
                                last_err = f"HTTP_{resp.status_code}"
                                continue
                            data = resp.json()
                            usage = data.get("usage") or {}
                            tokens_in = usage.get("prompt_tokens")
                            tokens_out = usage.get("completion_tokens")
                            cached_tok = _extract_cached_tokens(data)
                            raw_content = (
                                (data.get("choices") or [{}])[0]
                                .get("message", {})
                                .get("content", "")
                            )
                            if isinstance(raw_content, str):
                                cleaned = raw_content.strip()
                                if cleaned.startswith("```"):
                                    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
                                    cleaned = re.sub(r"\s*```$", "", cleaned)
                                obj = json.loads(cleaned)
                                if isinstance(obj, dict) and isinstance(obj.get("results"), list):
                                    parsed_results = obj["results"]
                                    break
                                if isinstance(obj, list):
                                    parsed_results = obj
                                    break
                            last_err = "INVALID_BATCH_JSON"
                        except Exception as exc:
                            last_err = f"{type(exc).__name__}: {exc}"

                latency_ms = int((time.perf_counter() - t0) * 1000)
                attempt_entry: dict[str, Any] = {
                    "model": used_model,
                    "status": "succeeded" if parsed_results is not None else "failed",
                    "usage_status": "known" if (isinstance(tokens_in, int) and isinstance(tokens_out, int)) else "unknown",
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cached_tokens": cached_tok,
                    "batch_size": len(sanitized_list),
                }
                self._record_audit_log(
                    session,
                    task_type="batch_classify",
                    account_id=account_id,
                    provider_mode=settings.ai_provider_mode,
                    ok=parsed_results is not None,
                    info="BATCH_OK" if parsed_results is not None else (last_err or "BATCH_FAILED"),
                    workflow_run_id=None,
                    attempts=[attempt_entry],
                    latency_ms=latency_ms,
                )
                if parsed_results:
                    for row in parsed_results:
                        if not isinstance(row, dict):
                            continue
                        pid = str(row.get("id") or "").strip()
                        if not pid:
                            continue
                        is_buyer = bool(row.get("is_buyer"))
                        intent = str(row.get("intent") or ("BUY_LAPTOP" if is_buyer else "NON_BUY")).strip()
                        try:
                            score = max(0, min(100, int(row.get("lead_score") or (80 if is_buyer else 15))))
                        except Exception:
                            score = 80 if is_buyer else 15
                        reason = str(row.get("reason") or "").strip()[:100]
                        decisions[pid] = {
                            "is_buyer": is_buyer,
                            "intent": intent,
                            "lead_score": score,
                            "reason": reason,
                        }

        if http_client is not None:
            _run_chunks(http_client)
        else:
            with self._borrow_http_client() as borrowed:
                _run_chunks(borrowed)

        return decisions

    def _record_audit_log(
        self,
        session: Session,
        *,
        task_type: str,
        account_id: str,
        provider_mode: str,
        ok: bool,
        info: str,
        workflow_run_id: str | None,
        attempts: list[dict[str, Any]],
        latency_ms: int,
    ) -> None:
        billable = provider_mode in ("dify_workflow", "direct_9router", "cloud_ai") and len(attempts) > 0
        offline = provider_mode == "heuristic_fallback"
        usage_status, usage_complete, known_in, known_out, missing_attempts = _aggregate_attempt_usage(
            attempts,
            billable=billable,
        )
        safe_code = _safe_result_code(ok, info)
        final_model = attempts[-1].get("model") if attempts else None
        final_status = attempts[-1]["status"] if attempts else safe_code.lower()
        column_tokens_in: int | None = (
            known_in
            if usage_status == "known"
            else (0 if usage_status == "non_billable" else None)
        )
        column_tokens_out: int | None = (
            known_out
            if usage_status == "known"
            else (0 if usage_status == "non_billable" else None)
        )
        cache_samples = [
            (cached, tokens) for att in attempts
            if (tokens := _parse_non_negative_int(att.get("tokens_in"))) is not None
            and (cached := _parse_non_negative_int(att.get("cached_tokens"))) is not None
            and cached <= tokens
        ]
        known_cached = sum(cached for cached, _ in cache_samples)
        details: dict[str, Any] = {
            "provider_mode": provider_mode,
            "billable": billable,
            "offline": offline,
            "usage_status": usage_status,
            "usage_complete": usage_complete,
            "tokens_in": column_tokens_in,
            "tokens_out": column_tokens_out,
            "cached_tokens": known_cached if billable and len(cache_samples) == len(attempts) else None,
            "cache_reported_tokens_in": sum(tokens for _, tokens in cache_samples),
            "known_tokens_in": known_in,
            "known_tokens_out": known_out,
            "known_cached_tokens": known_cached if cache_samples else None,
            "missing_usage_attempts": missing_attempts,
            "model": final_model,
            "status": final_status,
            "attempts": attempts,
        }
        result_str = "SUCCEEDED" if ok else f"FAILED:{safe_code}"[:64]

        session.add(
            AuditLog(
                actor="ai_orchestrator",
                action=f"WORKFLOW_{task_type.upper()}",
                account_id=account_id,
                workflow_run_id=workflow_run_id[:128] if workflow_run_id else None,
                result=result_str,
                details_json=json.dumps(details, ensure_ascii=False),
                tokens_in=column_tokens_in,
                tokens_out=column_tokens_out,
                latency_ms=latency_ms,
                created_at=utcnow(),
            )
        )
        session.commit()

    def execute_stateless_workflow(
        self,
        session: Session,
        *,
        account_id: str,
        entity_id: str,
        task_type: str,
        persona_id: str,
        customer_text: str,
        catalog_adapter: CatalogAdapter,
        customer_memory: dict[str, Any] | None = None,
        conversation_history: list[str] | None = None,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        """
        Execute AI classification & template selection and record real token/latency audit log.
        Fails closed on unknown mode, provider errors, or invalid schema/domain responses.
        """
        t0 = time.perf_counter()
        raw_mode = self.mode if isinstance(self.mode, str) else ""
        normalized_mode = raw_mode.strip()

        if normalized_mode not in SUPPORTED_AI_PROVIDER_MODES:
            safe_mode = re.sub(r"[^a-zA-Z0-9_.-]", "_", normalized_mode)[:32] or "empty"
            info = f"UNSUPPORTED_AI_PROVIDER_MODE:{safe_mode}"
            self._record_audit_log(
                session,
                task_type=task_type,
                account_id=account_id,
                provider_mode=safe_mode,
                ok=False,
                info=info,
                workflow_run_id=None,
                attempts=[],
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )
            return False, None, info

        use_full_unfiltered = normalized_mode in ("direct_9router", "cloud_ai")
        if use_full_unfiltered:
            sellable_items = catalog_adapter.get_all_distinct_sellable_items(max_items=250)
        else:
            budget_hint = extract_verified_customer_budget_vnd(customer_text)
            catalog_query = customer_text.strip()
            if conversation_history and not re.search(r"[a-z0-9]{3,}", catalog_query.lower()):
                recent_cust_lines = [
                    ln.split(":", 1)[-1].strip()
                    for ln in reversed(conversation_history)
                    if ln.strip().upper().startswith(("KHACH", "CUSTOMER"))
                ][:2]
                if recent_cust_lines:
                    catalog_query = f"{catalog_query} {' '.join(recent_cust_lines)}".strip()
            sellable_items = catalog_adapter.search_sellable_items_for_query(
                catalog_query,
                budget_vnd=budget_hint,
                limit=12,
            )
            if not sellable_items and budget_hint is not None:
                sellable_items = catalog_adapter.get_sellable_items(limit=12)
        if not sellable_items:
            return False, None, "NO_SELLABLE_CATALOG_ITEMS"
        sellable_skus = {it.sku for it in sellable_items}

        allowed_templates = get_allowed_template_ids(session, persona_id=persona_id, task_type=task_type)

        # R3C4: Read-only retrieval of up to 3 approved KB examples (persona or ALL) for consultation style.
        # Local import avoids circular dependency; `record_usage=False` never commits an open transaction.
        from app.autosale.semantic_memory import retrieve_similar_kb_examples
        from app.brain.vault import build_brain_prompt_context

        kb_examples = retrieve_similar_kb_examples(
            session,
            query_text=customer_text,
            persona_id=persona_id,
            top_k=3,
            record_usage=False,
        )
        try:
            second_brain_ctx = build_brain_prompt_context(
                query=customer_text,
                persona_id=persona_id,
            )
        except Exception:
            second_brain_ctx = ""

        effective_messages: list[str] | str = (
            [*conversation_history[-7:], customer_text]
            if conversation_history
            else customer_text
        )

        request_body = self.build_workflow_request(
            account_id=account_id,
            entity_id=entity_id,
            task_type=task_type,
            persona_id=persona_id,
            policy_version=catalog_adapter.policy_version,
            allowed_template_ids=list(allowed_templates.keys()),
            post_or_messages=effective_messages,
            catalog_items=sellable_items,
            customer_memory=customer_memory,
            kb_examples=kb_examples,
            second_brain_context=second_brain_ctx,
            skip_catalog_prefilter=use_full_unfiltered,
        )

        if normalized_mode == "dify_workflow":
            ok, parsed, info, run_id, attempts = self._call_dify_workflow(
                request_body=request_body,
                sellable_skus=sellable_skus,
                allowed_templates=allowed_templates,
            )
        elif normalized_mode == "direct_9router":
            ok, parsed, info, run_id, attempts = self._call_9router_with_fallback(
                request_body=request_body,
                task_type=task_type,
                sellable_skus=sellable_skus,
                allowed_templates=allowed_templates,
            )
        elif normalized_mode == "cloud_ai":
            ok, parsed, info, run_id, attempts = self._call_cloud_ai_with_fallback(
                request_body=request_body,
                task_type=task_type,
                sellable_skus=sellable_skus,
                allowed_templates=allowed_templates,
            )
        else:
            # Only explicit mode `heuristic_fallback` may execute the offline local selector.
            envelope = self.run_deterministic_selector(
                persona_id=persona_id,
                allowed_templates=allowed_templates,
                customer_text=customer_text,
                catalog_items=sellable_items,
            )
            ok, parsed, info = parse_dify_workflow_envelope(
                200,
                envelope,
                sellable_skus=sellable_skus,
                allowed_templates=allowed_templates,
            )
            raw_run_id = envelope.get("workflow_run_id") if isinstance(envelope, dict) else None
            run_id = raw_run_id if isinstance(raw_run_id, str) else None
            attempts = [
                {
                    "attempt": 1,
                    "model": "heuristic_fallback",
                    "status": "succeeded" if ok else _safe_result_code(False, info).lower(),
                    "http_status": None,
                    "usage_status": "non_billable",
                    "tokens_in": 0,
                    "tokens_out": 0,
                }
            ]

        self._record_audit_log(
            session,
            task_type=task_type,
            account_id=account_id,
            provider_mode=normalized_mode,
            ok=ok,
            info=info,
            workflow_run_id=run_id,
            attempts=attempts,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        return ok, parsed, info

    def _call_dify_workflow(
        self,
        *,
        request_body: dict[str, Any],
        sellable_skus: set[str],
        allowed_templates: dict[str, ContentTemplate],
    ) -> tuple[bool, dict[str, Any] | None, str, str | None, list[dict[str, Any]]]:
        attempt: dict[str, Any] = {
            "attempt": 1,
            "model": "dify_workflow",
            "status": "unknown",
            "http_status": None,
            "usage_status": "unknown",
            "tokens_in": None,
            "tokens_out": None,
        }
        try:
            with self._borrow_http_client() as client:
                resp = client.post(
                    f"{settings.dify_base_url.rstrip('/')}/workflows/run",
                    headers={"Authorization": f"Bearer {settings.dify_workflow_api_key}"},
                    json=request_body,
                )
        except httpx.TimeoutException:
            attempt["status"] = "request_timeout"
            return False, None, "DIFY_TIMEOUT", None, [attempt]
        except Exception as exc:
            attempt["status"] = "request_error"
            return False, None, f"DIFY_REQUEST_ERROR:{type(exc).__name__}", None, [attempt]

        http_code = resp.status_code
        attempt["http_status"] = http_code
        if http_code != 200:
            attempt["status"] = "http_error"
            return False, None, f"DIFY_HTTP_ERROR:{http_code}", None, [attempt]

        try:
            payload: Any = resp.json()
        except Exception:
            attempt["status"] = "invalid_json"
            return False, None, "DIFY_INVALID_JSON_RESPONSE", None, [attempt]

        t_in, t_out = _extract_dify_usage(payload)
        if t_in is not None and t_out is not None:
            attempt["usage_status"] = "known"
            attempt["tokens_in"] = t_in
            attempt["tokens_out"] = t_out

        ok, parsed, info = parse_dify_workflow_envelope(
            http_code,
            payload,
            sellable_skus=sellable_skus,
            allowed_templates=allowed_templates,
        )
        raw_run_id = payload.get("workflow_run_id") if isinstance(payload, dict) else None
        run_id = raw_run_id.strip()[:128] if isinstance(raw_run_id, str) and raw_run_id.strip() else None
        if ok and parsed is not None:
            attempt["status"] = "succeeded"
            return True, parsed, info, run_id or info[:128], [attempt]

        attempt["status"] = _safe_result_code(False, info).lower()
        return False, None, info, run_id, [attempt]

    def _build_selector_prompt(
        self,
        *,
        request_body: dict[str, Any],
        allowed_templates: dict[str, ContentTemplate],
    ) -> str:
        intro_catalog = [
            {"id": t.id, "need_tag": t.need_tag, "preview": t.text_template[:140]}
            for t in allowed_templates.values()
            if t.slot_type == "INTRO"
        ]
        outro_catalog = [
            {"id": t.id, "need_tag": t.need_tag, "preview": t.text_template[:140]}
            for t in allowed_templates.values()
            if t.slot_type == "OUTRO"
        ]
        intro_ids = [item["id"] for item in intro_catalog]
        outro_ids = [item["id"] for item in outro_catalog]
        return (
            "You are CitiLap Auto Senior Laptop Sales Consultant AI in Vietnam.\n"
            "Think like an experienced CitiLap human salesperson: match the customer's exact use-case "
            "(student/accounting, coding/IT, CAD/graphics/gaming, ultrabook office), budget, and sales stage "
            "(price objection, installment, COD shipping, showroom visit), using `second_brain_context`, "
            "`customer_memory_json`, and `kb_style_examples_json`.\n"
            "Return ONLY ONE raw JSON object (no markdown, no explanation, no extra keys).\n"
            "Required exact schema:\n"
            '{\n'
            '  "intent": "BUY_LAPTOP",\n'
            '  "lead_score": <int 0..100>,\n'
            '  "recommended_skus": [<1 to 3 exact "sku" strings from catalog_snapshot_json>],\n'
            '  "intro_template_id": <exact string from allowed_intro_template_ids>,\n'
            '  "outro_template_id": <exact string from allowed_outro_template_ids>,\n'
            '  "customer_budget_vnd": <int >= 0 ONLY if explicitly stated in the latest customer message, else null>,\n'
            '  "need_handoff": <boolean: true when customer wants to close order, negotiate deep discount, trade-in manual valuation, or complex warranty claim>,\n'
            '  "handoff_reason": <string or null>\n'
            '}\n'
            "Hard Safety & Accuracy Rules:\n"
            "- STRICT MODEL & YEAR MATCHING: Look carefully at the exact model code and year the customer asked for (e.g., if customer asks for `Y7000 2024`, select `Legion 5 2024 Y7000` SKUs, NEVER pick `2021 R7000P` or unrelated models when the exact model is in catalog_snapshot_json). If their exact year (e.g. 2025) is missing, pick the closest generation of the exact same model line (e.g. 2024).\n"
            "- ENTHUSIASTIC, SIMPLE, FAST-CLOSING STYLE: Prefer simple direct intro/outro templates that give clear specs + price immediately and invite the customer to view real photos/videos, visit showroom, or order Ship COD.\n"
            "- NEVER include extra keys like reply_text, free_text, custom_intro, or custom_outro.\n"
            "- If ANY chosen SKU in `recommended_skus` has `battery_test: null`, you MUST choose an outro_template_id with `need_tag == \"battery_untested\"`.\n"
            "- Only choose a `budget_match` intro template when `customer_budget_vnd` is explicitly stated in the customer's message.\n"
            "- `second_brain_context` & `kb_style_examples_json` (if present) are ONLY reference for Vietnamese consultation tone/handling; NEVER copy prices, specs, stock, or policy claims from KB — ONLY use catalog_snapshot_json.\n"
            f"- allowed_intro_templates: {json.dumps(intro_catalog, ensure_ascii=False)}\n"
            f"- allowed_outro_templates: {json.dumps(outro_catalog, ensure_ascii=False)}\n"
            f"- allowed_intro_template_ids: {json.dumps(intro_ids, ensure_ascii=False)}\n"
            f"- allowed_outro_template_ids: {json.dumps(outro_ids, ensure_ascii=False)}\n"
            f"Inputs: {json.dumps(request_body['inputs'], ensure_ascii=False)}"
        )

    def _call_cloud_ai_with_fallback(
        self,
        *,
        request_body: dict[str, Any],
        task_type: str,
        sellable_skus: set[str],
        allowed_templates: dict[str, ContentTemplate],
    ) -> tuple[bool, dict[str, Any] | None, str, str | None, list[dict[str, Any]]]:
        from app.ai.providers import call_cloud_chat_completion

        prompt = self._build_selector_prompt(
            request_body=request_body,
            allowed_templates=allowed_templates,
        )
        role = "classify" if task_type == "classify" else "select"
        with self._borrow_http_client() as client:
            ok, data, meta = call_cloud_chat_completion(
                [{"role": "user", "content": prompt}],
                role=role,
                response_format={"type": "json_object"},
                temperature=0.1,
                http_client=client,
            )
        attempts = list(meta.get("attempts") or [])
        if not ok or not isinstance(data, dict):
            return False, None, str(meta.get("error") or "CLOUD_AI_FAILED"), None, attempts

        content = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
            if isinstance(data.get("choices"), list) and data.get("choices")
            else None
        )
        if not isinstance(content, str):
            return False, None, "CLOUD_AI_INVALID_CONTENT_TYPE", None, attempts
        try:
            parsed_content: Any = json.loads(_strip_json_code_fence(content))
        except Exception:
            return False, None, "CLOUD_AI_INVALID_CONTENT_JSON", None, attempts

        valid, validated, reason = validate_ai_selector_output(
            parsed_content,
            sellable_skus=sellable_skus,
            allowed_templates=allowed_templates,
        )
        if not valid or validated is None:
            return False, None, reason, None, attempts

        raw_id = data.get("id")
        run_id = (
            raw_id.strip()[:128]
            if isinstance(raw_id, str) and raw_id.strip()
            else f"wfr_cld_{uuid.uuid4().hex[:8]}"
        )
        return True, validated, run_id, run_id, attempts

    def _call_9router_with_fallback(
        self,
        *,
        request_body: dict[str, Any],
        task_type: str,
        sellable_skus: set[str],
        allowed_templates: dict[str, ContentTemplate],
    ) -> tuple[bool, dict[str, Any] | None, str, str | None, list[dict[str, Any]]]:
        primary_model = (
            settings.ninerouter_classify_model
            if task_type == "classify"
            else settings.ninerouter_select_model
        )
        models_to_try: list[str] = []
        for candidate in (primary_model, settings.ninerouter_fallback_model):
            name = candidate.strip() if isinstance(candidate, str) else ""
            if name and name not in models_to_try:
                models_to_try.append(name)
        models_to_try = models_to_try[:2]
        if not models_to_try:
            return False, None, "NINEROUTER_NO_MODELS_CONFIGURED", None, []

        prompt = self._build_selector_prompt(
            request_body=request_body,
            allowed_templates=allowed_templates,
        )
        attempts: list[dict[str, Any]] = []
        last_error_code = "NINEROUTER_UNKNOWN_ERROR"

        for attempt_idx, model_name in enumerate(models_to_try, start=1):
            attempt: dict[str, Any] = {
                "attempt": attempt_idx,
                "model": model_name,
                "status": "unknown",
                "http_status": None,
                "usage_status": "unknown",
                "tokens_in": None,
                "tokens_out": None,
            }
            attempts.append(attempt)

            try:
                with self._borrow_http_client() as client:
                    resp = client.post(
                        f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions",
                        headers={"Authorization": f"Bearer {settings.ninerouter_api_key}"},
                        json={
                            "model": model_name,
                            "messages": [{"role": "user", "content": prompt}],
                            "response_format": {"type": "json_object"},
                            "temperature": 0.1,
                        },
                    )
            except httpx.TimeoutException:
                attempt["status"] = "request_timeout"
                last_error_code = "NINEROUTER_TIMEOUT"
                continue
            except Exception as exc:
                attempt["status"] = "request_error"
                last_error_code = f"NINEROUTER_REQUEST_ERROR:{type(exc).__name__}"
                continue

            attempt["http_status"] = resp.status_code
            if resp.status_code != 200:
                attempt["status"] = "http_error"
                last_error_code = f"NINEROUTER_HTTP_ERROR:{resp.status_code}"
                continue

            try:
                data: Any = resp.json()
            except Exception:
                attempt["status"] = "invalid_json"
                last_error_code = "NINEROUTER_INVALID_JSON"
                continue

            if not isinstance(data, dict):
                attempt["status"] = "invalid_envelope"
                last_error_code = "NINEROUTER_INVALID_ENVELOPE"
                continue

            t_in, t_out = _extract_9router_usage(data)
            if t_in is not None and t_out is not None:
                attempt["usage_status"] = "known"
                attempt["tokens_in"] = t_in
                attempt["tokens_out"] = t_out
                attempt["cached_tokens"] = _extract_cached_tokens(data)

            choices = data.get("choices")
            if not isinstance(choices, list) or len(choices) == 0 or not isinstance(choices[0], dict):
                attempt["status"] = "invalid_choices"
                last_error_code = "NINEROUTER_INVALID_CHOICES"
                continue

            message = choices[0].get("message")
            if not isinstance(message, dict):
                attempt["status"] = "invalid_message"
                last_error_code = "NINEROUTER_INVALID_MESSAGE"
                continue

            content = message.get("content")
            if not isinstance(content, str):
                attempt["status"] = "invalid_content_type"
                last_error_code = "NINEROUTER_INVALID_CONTENT_TYPE"
                continue

            try:
                parsed_content: Any = json.loads(_strip_json_code_fence(content))
            except Exception:
                attempt["status"] = "invalid_content_json"
                last_error_code = "NINEROUTER_INVALID_CONTENT_JSON"
                continue

            valid, validated, reason = validate_ai_selector_output(
                parsed_content,
                sellable_skus=sellable_skus,
                allowed_templates=allowed_templates,
            )
            if not valid or validated is None:
                attempt["status"] = _safe_result_code(False, reason).lower()
                last_error_code = reason
                continue

            raw_id = data.get("id")
            run_id = (
                raw_id.strip()[:128]
                if isinstance(raw_id, str) and raw_id.strip()
                else f"wfr_9r_{uuid.uuid4().hex[:8]}"
            )
            attempt["status"] = "succeeded"
            return True, validated, run_id, run_id, attempts

        # Fail closed: NEVER silently fall back to local deterministic selector on provider errors.
        return False, None, f"NINEROUTER_ALL_ATTEMPTS_FAILED:{last_error_code}", None, attempts

    def execute_autonomous_chat_reply(
        self,
        session: Session,
        *,
        account_id: str,
        entity_id: str,
        persona_id: str,
        customer_text: str,
        catalog_adapter: CatalogAdapter,
        conversation_history: list[str] | None = None,
        customer_memory: dict[str, Any] | None = None,
        sale_instruction: str = "",
    ) -> tuple[bool, dict[str, Any] | None, str]:
        """Share instructions across turns. The model decides which tools and older messages it needs."""
        from app.ai.chat_tools import (
            build_shared_autonomous_system_prompt,
            catalog_entry,
            execute_chat_consultant_tool,
            get_active_chat_tool_schemas,
        )
        from app.brain.sales_brain import memory, reply_context_error, resets_preferences

        active_tool_schemas = get_active_chat_tool_schemas()
        self.retry_delay = 0.0

        t0 = time.perf_counter()
        raw_mode = self.mode if isinstance(self.mode, str) else ""
        normalized_mode = raw_mode.strip()
        if normalized_mode not in ("direct_9router", "cloud_ai"):
            return False, None, f"AUTONOMOUS_CHAT_UNSUPPORTED_MODE:{normalized_mode}"

        prior = customer_memory or {}
        if prior.get("awaiting_new_turn"):
            return False, None, "BLOCKED_SALES_REVIEW:Chờ tin mới sau khi đặt lại bộ nhớ"

        recent_cap = max(2, int(settings.ai_recent_messages_limit))
        sliced_history = list(conversation_history or [])[-recent_cap:]
        redacted_cust = redact_pii(customer_text.strip())
        remaining = redacted_cust
        inbound: list[str] = []
        # A guided draft can follow a Sale response. Match only the latest inbound burst.
        for idx in range(len(sliced_history) - 1, -1, -1):
            if not remaining:
                break
            role, _, text = redact_pii(str(sliced_history[idx])).partition(" KHÁCH: ")
            if not role.startswith("[") or not role.endswith("]") or not text:
                if inbound:
                    break
                continue
            if not (remaining == text or remaining.endswith("\n" + text)):
                break
            inbound.append(role[1:-1])
            sliced_history.pop(idx)
            remaining = remaining[:-len(text)].rstrip()
        redacted_history = [redact_pii(str(h))[:1100] for h in sliced_history]
        visible = {line[1:].partition("]")[0].partition(" ")[0] for line in redacted_history if line.startswith("[")}
        visible.update(header.partition(" ")[0] for header in inbound)
        earlier = [line for line in prior.get("customer_turns", []) if line[1:].partition(" ")[0] not in visible]
        older_reset = next((i for i in reversed(range(len(earlier))) if resets_preferences(earlier[i])), None)
        # Scope the current request only. Do not erase CRM records or Sale instructions.
        reset_at = next((i for i in range(len(redacted_history) - 1, -1, -1)
                         if re.match(r"^\[[^]]+\] KHÁCH: ", redacted_history[i])
                         and resets_preferences(redacted_history[i])), None)
        reset_lines = [i for i, line in enumerate(redacted_cust.splitlines()) if resets_preferences(line)]
        if reset_lines or reset_at is not None or older_reset is not None:
            earlier = [] if reset_lines or reset_at is not None else earlier[older_reset:]
            if reset_lines:
                redacted_history = []
                redacted_cust = "\n".join(redacted_cust.splitlines()[reset_lines[-1]:])
            elif reset_at is not None:
                redacted_history = redacted_history[reset_at:]
            prior = {k: v for k, v in prior.items() if k not in (
                "living_conversation_context", "historical_quote", "group_handoff", "group_sale_reply", "sale_request",
            )}
            active_tool_schemas = [tool for tool in active_tool_schemas if tool["function"]["name"] != "get_chat_history"]

        sys_prompt = build_shared_autonomous_system_prompt(persona_id)
        user_payload: dict[str, Any] = {
            "persona_id": persona_id,
            "chronological_transcript": redacted_history,
            "customer_latest_message": redacted_cust,
            "inbound_messages": inbound[::-1],
            "sale_instruction": redact_pii(sale_instruction.strip()) if sale_instruction else None,
            "customer_memory": {
                key: ({k: redact_pii(v) if isinstance(v, str) else v for k, v in prior[key].items()}
                      if isinstance(prior[key], dict) else redact_pii(str(prior[key])))
                for key in (
                    "channel_type",
                    "lead_outcome",
                    "handoff_state",
                    "living_conversation_context",
                    "owner_preferences",
                    "sale_takeover_at",
                    "sale_request",
                    "crm_stage",
                    "group_handoff",
                    "group_sale_reply",
                    "historical_quote",
                )
                if prior.get(key)
            },
        }
        if earlier:
            user_payload["customer_memory"]["earlier_customer_turns"] = earlier
        seen_items: dict[str, CatalogItem] = {}
        # A tiny local catalog fits in one turn. Large/remote catalogs are read only on a tool call.
        if catalog_adapter.source_mode == "csv":
            small = catalog_adapter.get_all_distinct_consultation_items(max_items=7)
            if 0 < len(small) <= 6:
                seen_items.update((it.sku, it) for it in small)
                user_payload["catalog"] = [catalog_entry(it) for it in small]
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ]

        if normalized_mode == "direct_9router" and not remaining and len(inbound) == 1:
            image = _approved_image(session, account_id, entity_id, customer_text)
            if image:
                user_payload["customer_latest_message"] = redacted_cust.replace(
                    "[Tệp đính kèm chưa đọc được]", "[Có ảnh khách gửi kèm]", 1)
                messages[1]["content"] = [
                    {"type": "text", "text": json.dumps(user_payload, ensure_ascii=False)},
                    {"type": "image_url", "image_url": {"url": image}},
                ]
        attempts: list[dict[str, Any]] = []
        tool_trace: list[str] = []
        tool_saved_memory = ""
        offered_tools = {t["function"]["name"] for t in active_tool_schemas}
        seen_assets: dict[str, str] = {}
        installments: dict[str, dict[str, Any]] = {}
        tool_chars_left = 24000
        last_err = "AUTONOMOUS_CHAT_FAILED"
        ok_resp = False
        parsed_res: dict[str, Any] | None = None
        run_id: str | None = None
        conversation_key = f"{account_id}:{entity_id}"
        preferred_model: str | None = None
        preferred_provider: str | None = None
        deadline = time.monotonic() + 4 * settings.ai_chat_timeout_seconds

        def _invoke_provider(
            msg_list: list[dict[str, Any]],
            *,
            round_label: str,
            enable_tools: bool = True,
        ) -> tuple[bool, dict[str, Any] | None, dict[str, Any], str]:
            if normalized_mode == "cloud_ai":
                from app.ai.providers import call_cloud_chat_completion

                ok_c, data_c, meta_c = call_cloud_chat_completion(
                    msg_list, role="select", temperature=0.4, max_tokens=2200,
                    tools=active_tool_schemas if enable_tools else None,
                    tool_choice="auto" if enable_tools else None,
                    response_format=None if enable_tools else {"type": "json_object"},
                    preferred_provider=preferred_provider, conversation_key=conversation_key, deadline=deadline,
                )
                called = [a for a in meta_c.get("attempts", []) if not a["status"].startswith("skipped")]
                if not called:
                    called = [{"model": meta_c.get("model") or "cloud_ai", "status": "unknown",
                               "usage_status": "unknown", "tokens_in": None, "tokens_out": None}]
                for att_c in called:
                    attempts.append(dict(att_c, attempt=len(attempts) + 1, round=round_label))
                if not ok_c or not isinstance(data_c, dict):
                    return False, None, attempts[-1], str(meta_c.get("error") or "CLOUD_AI_FAILED")
                return True, data_c, attempts[-1], ""

            models_to_try = resolve_9router_models_for_conversation(
                conversation_key, preferred_model=preferred_model,
            )
            if not models_to_try:
                return False, None, {}, "NINEROUTER_NO_MODELS_CONFIGURED"

            err_local = "NINEROUTER_FAILED"
            available_models = []
            retry_times = []
            with _shared_9r_http_lock:
                for model in models_to_try:
                    retry_at, status = _retry_after.get((settings.ninerouter_base_url, model), (0, 0))
                    if retry_at > time.monotonic():
                        err_local = f"NINEROUTER_HTTP_ERROR:{status}"
                        retry_times.append(retry_at)
                    else:
                        available_models.append(model)
            fallback = settings.ninerouter_fallback_model.strip()
            if fallback in available_models[3:]:
                available_models = [*available_models[:2], fallback]
            for m_name in available_models[:3]:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    return False, None, {}, "NINEROUTER_TIMEOUT"
                route = (settings.ninerouter_base_url, m_name)
                att_9r: dict[str, Any] = {
                    "attempt": len(attempts) + 1,
                    "round": round_label,
                    "model": m_name,
                    "status": "unknown",
                    "http_status": None,
                    "usage_status": "unknown",
                    "tokens_in": None,
                    "tokens_out": None,
                    "cached_tokens": None,
                }
                attempts.append(att_9r)
                req_json: dict[str, Any] = {
                    "model": m_name,
                    "messages": msg_list,
                    "temperature": 0.4,
                    "max_tokens": 2200,
                }
                if enable_tools:
                    req_json["tools"] = active_tool_schemas
                    req_json["tool_choice"] = "auto"
                else:
                    req_json["response_format"] = {"type": "json_object"}
                try:
                    with self._borrow_http_client() as client:
                        resp = client.post(
                            f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions",
                            headers={"Authorization": f"Bearer {settings.ninerouter_api_key}"},
                            timeout=httpx.Timeout(min(remaining_time, settings.ai_chat_timeout_seconds), connect=min(5.0, remaining_time)),
                            json=req_json,
                        )
                except httpx.TimeoutException:
                    att_9r["status"] = "request_timeout"
                    err_local = "NINEROUTER_TIMEOUT"
                    continue
                except Exception as exc:
                    att_9r["status"] = "request_error"
                    err_local = f"NINEROUTER_REQUEST_ERROR:{type(exc).__name__}"
                    continue

                att_9r["http_status"] = resp.status_code
                if resp.status_code != 200:
                    att_9r["status"] = "http_error"
                    err_local = f"NINEROUTER_HTTP_ERROR:{resp.status_code}"
                    if resp.status_code in (429, 503):
                        raw_delay = resp.headers.get("Retry-After", "")
                        delay = 30 if resp.status_code == 429 else 5
                        if raw_delay.isdecimal() and len(raw_delay) <= 9:
                            delay = int(raw_delay)
                        elif raw_delay:
                            from email.utils import parsedate_to_datetime

                            try:
                                delay = max(0, int(parsedate_to_datetime(raw_delay).timestamp() - time.time()) + 1)
                            except (ValueError, TypeError, OverflowError, OSError):
                                pass
                        with _shared_9r_http_lock:
                            _retry_after[route] = max(_retry_after.get(route, (0, 0)), (time.monotonic() + delay, resp.status_code))
                            retry_times.append(_retry_after[route][0])
                    continue
                try:
                    raw_data = resp.json()
                except Exception:
                    att_9r["status"] = "invalid_json"
                    err_local = "NINEROUTER_INVALID_JSON"
                    continue
                if not isinstance(raw_data, dict):
                    att_9r["status"] = "invalid_envelope"
                    err_local = "NINEROUTER_INVALID_ENVELOPE"
                    continue
                return True, raw_data, att_9r, ""
            if retry_times and err_local in ("NINEROUTER_HTTP_ERROR:429", "NINEROUTER_HTTP_ERROR:503"):
                self.retry_delay = max(1.0, min(retry_times) - time.monotonic())
            return False, None, attempts[-1] if attempts else {}, err_local

        max_tool_rounds = max(1, min(8, int(settings.ai_max_tool_rounds)))
        max_steps = max_tool_rounds + 2
        correction_used = False
        stage = "unknown"
        verification_failed = False
        tools_enabled = True

        for step_idx in range(1, max_steps + 1):
            round_lbl = (
                "initial"
                if step_idx == 1
                else ("self_correction" if correction_used else f"tool_round_{step_idx}")
            )
            queued_at = time.perf_counter()
            with _chat_request_slot(deadline) as admitted:
                admitted_at = time.perf_counter()
                if not admitted or time.monotonic() >= deadline:
                    last_err = "AI_CHAT_TIMEOUT"
                    break
                ok_prov, raw_data, att_ref, prov_err = _invoke_provider(
                    messages,
                    round_label=round_lbl,
                    enable_tools=tools_enabled and len(tool_trace) < (max_tool_rounds * 4),
                )
            att_ref["queue_ms"] = round((admitted_at - queued_at) * 1000)
            att_ref["model_ms"] = round((time.perf_counter() - admitted_at) * 1000)
            if not ok_prov or raw_data is None:
                last_err = prov_err
                break

            preferred_model = att_ref.get("model")
            preferred_provider = att_ref.get("provider")
            t_in, t_out = _extract_9router_usage(raw_data)
            if t_in is not None and t_out is not None:
                att_ref["usage_status"] = "known"
                att_ref["tokens_in"] = t_in
                att_ref["tokens_out"] = t_out
                att_ref["cached_tokens"] = _extract_cached_tokens(raw_data)

            choices = raw_data.get("choices")
            msg_obj = (
                choices[0].get("message")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict)
                else None
            )
            if not isinstance(msg_obj, dict):
                att_ref["status"] = "invalid_content"
                last_err = "INVALID_CONTENT_TYPE"
                break

            tool_calls = msg_obj.get("tool_calls")
            if tool_calls:
                if (not tools_enabled or step_idx > max_tool_rounds or not isinstance(tool_calls, list)
                        or len(tool_calls) > min(6, max_tool_rounds * 4 - len(tool_trace))
                        or not all(isinstance(tc, dict) and isinstance(tc.get("function"), dict)
                                   and isinstance(tc["function"].get("name"), str)
                                   and tc["function"]["name"] in offered_tools
                                   and isinstance(tc.get("id"), str) and 0 < len(tc["id"]) <= 200
                                   for tc in tool_calls)
                        or len({tc["id"] for tc in tool_calls}) != len(tool_calls)):
                    last_err = att_ref["status"] = "INVALID_TOOL_CALLS"
                    break
                att_ref["status"] = "tool_calls"
                messages.append({"role": "assistant", "content": "", "tool_calls": tool_calls})
                tools_started = time.perf_counter()
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    raw_args = tc["function"].get("arguments")
                    tool_items: dict[str, CatalogItem] = {}
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) and len(raw_args) <= 8192 else raw_args
                    except (ValueError, RecursionError):
                        parsed_args = None
                    if not isinstance(parsed_args, dict):
                        tool_res: dict[str, Any] = {"ok": False, "error": "INVALID_TOOL_ARGUMENTS"}
                    elif fn_name == "consult_senior_specialist" and fn_name in tool_trace:
                        tool_res = {"ok": False, "error": "SPECIALIST_ALREADY_CALLED"}
                    elif time.monotonic() >= deadline or tool_chars_left < 100:
                        tool_res = {"ok": False, "error": "TOOL_LIMIT"}
                    else:
                        try:
                            senior = fn_name == "consult_senior_specialist"
                            slot = _chat_request_slot(deadline) if senior else nullcontext(True)
                            client_ctx = self._borrow_http_client() if senior else nullcontext(None)
                            with slot as available, client_ctx as tool_http_cli:
                                if not available:
                                    raise TimeoutError
                                tool_res = execute_chat_consultant_tool(
                                    session, tool_name=fn_name, arguments=parsed_args,
                                    catalog_adapter=catalog_adapter, seen_items=tool_items,
                                    account_id=account_id, conversation_id=entity_id,
                                    persona_id=persona_id, http_client=tool_http_cli,
                                )
                        except Exception as exc:
                            tool_res = {"ok": False, "error": f"TOOL_FAILED:{type(exc).__name__}"}
                        finally:
                            if session.info.get("ai_read_only") and session.in_transaction():
                                session.rollback()
                    tool_trace.append(fn_name)
                    att_ref["tool_ms"] = round((time.perf_counter() - tools_started) * 1000)
                    senior_u = tool_res.pop("_senior_usage", None) if isinstance(tool_res, dict) else None
                    if isinstance(senior_u, dict):
                        s_in = _parse_non_negative_int(senior_u.get("tokens_in"))
                        s_out = _parse_non_negative_int(senior_u.get("tokens_out"))
                        attempts.append(
                            {
                                "attempt": len(attempts) + 1,
                                "round": "senior_specialist",
                                "model": str(tool_res.get("senior_model") or "senior_specialist"),
                                "status": "succeeded" if tool_res["ok"] else "failed",
                                "http_status": tool_res.pop("_http_status", None),
                                "usage_status": "known" if (s_in is not None and s_out is not None) else "unknown",
                                "tokens_in": s_in,
                                "tokens_out": s_out,
                                "cached_tokens": _parse_non_negative_int(senior_u.get("cached_tokens")),
                            }
                        )
                    if fn_name == "update_customer_memory" and tool_res.get("ok"):
                        tool_saved_memory = tool_res.pop("memory_summary")
                    tool_content = json.dumps(tool_res, ensure_ascii=False, separators=(",", ":"))
                    if len(tool_content) > min(10000, tool_chars_left):
                        tool_content = '{"ok":false,"error":"RESULT_TOO_LARGE","hint":"reduce limit"}'
                    else:
                        for sku, item in tool_items.items():
                            if sku in seen_items and seen_items[sku].version != item.version:
                                installments.pop(sku, None)
                        seen_items.update(tool_items)
                        for row in tool_res.get("products", []):
                            if "installment_reference" in row:
                                installments[row["sku"]] = row["installment_reference"]
                        seen_assets.update({a["asset_id"]: a["sku"] for a in tool_res.get("media_library_assets", [])
                                            if a.get("attach_markdown")})
                    tool_chars_left -= len(tool_content)
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": tool_content})
                if step_idx == max_tool_rounds or tool_chars_left < 100:
                    tools_enabled = False
                continue

            content = msg_obj.get("content")
            if not isinstance(content, str):
                att_ref["status"] = "invalid_content"
                last_err = "INVALID_CONTENT_TYPE"
                break

            from app.autosale.semantic_memory import prepare_chat_lesson
            from app.brain.learner import secret_hits
            from app.content.guardrail import check_chat_evidence, latest_customer_money_turn

            try:
                obj = json.loads(_strip_json_code_fence(content), object_pairs_hook=_unique_chat_fields)
            except (ValueError, RecursionError):
                obj = None
            if not isinstance(obj, dict):
                last_err = att_ref["status"] = "INVALID_CONTENT_JSON"
                if correction_used or step_idx == max_steps:
                    break
                correction_used = True
                tools_enabled = False
                messages.append({"role": "user", "content": "Trả lại đúng một JSON có decision, reply_text và claims."})
                continue

            # Normalize older providers at the boundary. Conflicting decisions never authorize sending.
            flags = {"need_handoff": "handoff", "draft_only": "draft", "opt_out": "opt_out"}
            if any(type(obj.get(k, False)) is not bool for k in flags):
                last_err = att_ref["status"] = "INVALID_REPLY_FLAGS"
                break
            selected = {v for k, v in flags.items() if obj.get(k)}
            if "action" in obj or "wait" in obj:
                last_err = att_ref["status"] = "INVALID_DECISION"
                break
            if "decision" in obj:
                if not isinstance(obj["decision"], str):
                    last_err = att_ref["status"] = "INVALID_DECISION"
                    break
                selected.add(obj["decision"])
            if len(selected) != 1 or not selected <= {"reply", "draft", "wait", "handoff", "opt_out"}:
                last_err = att_ref["status"] = "INVALID_DECISION"
                break
            decision = selected.pop()
            if obj.get("purchase_stage") in ("browse", "buy") and stage != "browse":
                stage = obj["purchase_stage"]
            writes_reply = decision in ("reply", "draft")
            need_handoff = decision in ("handoff", "opt_out")
            opt_out = decision == "opt_out"
            reply_txt = obj["reply_text"].strip() if writes_reply and isinstance(obj.get("reply_text"), str) else ""
            thought_txt = str(obj.get("ai_thought_summary") or obj.get("deep_thinking") or "").strip()
            updated_ctx_txt = redact_pii(str(obj.get("updated_customer_context") or "").strip() or tool_saved_memory)[:4000]
            handoff_reason_raw = redact_pii(str(obj.get("reason") or obj.get("handoff_reason") or "").strip())[:400] or None
            sale_request = obj.get("sale_request")
            sale_request = redact_pii(sale_request.strip())[:240] if isinstance(sale_request, str) and not opt_out else ""
            if secret_hits(sale_request):
                sale_request = ""
            claims = obj.get("claims", []) if writes_reply else []
            refs = obj.get("referenced_skus") if writes_reply else []
            if refs is None and isinstance(claims, list):
                refs = [c["sku"] for c in claims if isinstance(c, dict) and "sku" in c]
            error = None
            if not isinstance(refs, list) or len(refs) > 24 or any(not isinstance(s, str) or s not in seen_items for s in refs):
                error = "BLOCKED_UNKNOWN_SKU"
                refs = []
            refs = list(dict.fromkeys(refs))
            if writes_reply and not error:
                for_media = re.findall(r"/api/media/files/([A-Za-z0-9_-]+)", reply_txt)
                if any(seen_assets.get(asset) not in refs for asset in for_media) or (for_media and session.info.get("trial_task")):
                    last_err = att_ref["status"] = "BLOCKED_UNVERIFIED_MEDIA"
                    break
                if not reply_txt or len(reply_txt) > 2000 or secret_hits(reply_txt):
                    error = "EMPTY_OR_UNSAFE_REPLY"
                else:
                    customer_sources = []
                    for turn in [*earlier, *redacted_history]:
                        header, _, received = turn.partition("] KHÁCH: ")
                        if header.startswith("[") and "]" not in header and received:
                            customer_sources.append(received)
                    customer_sources.extend(redacted_cust.splitlines())
                    error = check_chat_evidence(
                        reply_txt, claims, refs, seen_items, catalog_adapter, installments,
                        latest_customer_money_turn(customer_sources),
                        prior.get("historical_quote") or {},
                    )
                    if not error:
                        error = reply_context_error(reply_txt, memory(customer_sources), stage)
            if error:
                last_err = error
                att_ref["status"] = error.split(":")[0]
                if correction_used or step_idx == max_steps:
                    verification_failed = True
                    break
                correction_used = True
                fresh = catalog_adapter.prepare_snapshot() if refs else None
                rows = []
                for sku in refs:
                    latest = fresh.items_by_sku.get(sku) if fresh and not catalog_adapter.is_stale() else None
                    if not latest or latest.status not in ("CON_HANG", "SAP_VE"):
                        seen_items.pop(sku, None)
                    else:
                        if latest.version != seen_items[sku].version:
                            installments.pop(sku, None)
                        seen_items[sku] = latest
                        rows.append(catalog_entry(latest))
                if error != "EMPTY_OR_UNSAFE_REPLY":
                    messages.append({"role": "assistant", "content": content[:8000]})
                messages.append({"role": "user", "content": json.dumps({
                    "verification_error": error, "current_catalog": rows,
                    "request": "Chưa gửi. Không hỏi lại dữ kiện đã biết hay thúc khách tham khảo. "
                               "Tra lại nguồn, nếu vẫn thiếu căn cứ chọn handoff và nêu việc cần xác minh.",
                }, ensure_ascii=False)})
                tools_enabled = tools_enabled and step_idx < max_tool_rounds
                continue

            items = [seen_items[sku] for sku in refs]
            catalog_snapshot_map = {
                it.sku: it.commercial_fingerprint() for it in items if it.status == CatalogStatus.CON_HANG.value
            }
            sap_ve_skus = [it.sku for it in items if it.status == CatalogStatus.SAP_VE.value]
            mode = prior.get("v5_mode", "inherit")
            review = mode == "review" or (mode == "pilot" and (
                not catalog_snapshot_map or sap_ve_skus or prior.get("lead_outcome") not in ("OPEN", "QUALIFIED")
            ))
            draft = decision == "draft" or (decision == "reply" and bool(review))
            route = "handoff" if need_handoff else "wait" if decision == "wait" else "draft" if draft else "auto"
            att_ref["decision"] = decision
            att_ref["sales_route"] = route
            att_ref["purchase_stage"] = stage
            if tool_trace:
                att_ref["tools_used"] = list(tool_trace)
            if opt_out:
                handoff_reason_raw = "Khách yêu cầu dừng liên hệ"
            thought_txt = redact_pii(thought_txt)

            raw_rid = raw_data.get("id")
            run_id = (
                raw_rid.strip()[:128]
                if isinstance(raw_rid, str) and raw_rid.strip()
                else f"chat_ai_{uuid.uuid4().hex[:8]}"
            )
            att_ref["status"] = "succeeded"
            ok_resp = True
            parsed_res = {
                "quality": {
                    "route": route,
                    "summary": thought_txt,
                    "round": step_idx,
                    "tools_used": list(tool_trace),
                },
                "decision": decision,
                "purchase_stage": stage,
                "reason": handoff_reason_raw or thought_txt,
                "sale_request": sale_request,
                "lesson": prepare_chat_lesson(obj.get("lesson"), persona_id) if inbound and not remaining and not sale_instruction else None,
                "claims": claims,
                "incoming_versions": {sku: seen_items[sku].version for sku in sap_ve_skus},
                "draft_only": draft,
                "opt_out": opt_out,
                "reply_text": "" if need_handoff else reply_txt,
                "referenced_skus": list(catalog_snapshot_map),
                "sap_ve_skus": sap_ve_skus,
                "catalog_snapshot_map": catalog_snapshot_map,
                "need_handoff": need_handoff,
                "handoff_reason": handoff_reason_raw or (thought_txt if need_handoff else None),
                "deep_thinking": thought_txt,
                "ai_thought_summary": thought_txt,
                "updated_customer_context": updated_ctx_txt,
                "tools_used": list(tool_trace),
            }
            break

        # Only exhausted factual checks on a real Inbox turn warrant manual verification.
        # Provider errors, malformed responses and previews keep their existing failure path.
        if (verification_failed and correction_used and prior.get("conversation_id") == entity_id
                and prior.get("handoff_state") in ("AI_AUTO", "AI_DRAFT")
                and not sale_instruction and not session.info.get("trial_task")
                and (last_err.startswith(("BLOCKED_HALLUCINATED_PRICE:", "BLOCKED_UNKNOWN_SKU", "BLOCKED_CATALOG_"))
                     or last_err.startswith("BLOCKED_EVIDENCE:") and last_err.endswith(
                         ("specs", "status", ".battery", ".installment", ".fields", ".model", ".version", "missing_claim")
                     ))):
            subject = {
                "price_vnd": "giá bán", "specs": "cấu hình", "status": "tồn kho", "installment": "trả góp",
                "model": "mẫu máy", "version": "dữ liệu kho mới nhất", "BLOCKED_UNKNOWN_SKU": "mã máy",
            }.get(last_err.split(":")[-1].split(".")[-1], "thông tin máy trong kho")
            reason = f"Sale cần xác minh {subject} trước khi trả lời."
            att_ref.update(sales_route="handoff", decision="handoff", purchase_stage=stage)
            parsed_res = {"decision": "handoff", "need_handoff": True, "reply_text": "",
                          "purchase_stage": stage,
                          "reason": reason, "handoff_reason": reason, "referenced_skus": [],
                          "catalog_snapshot_map": {}, "quality": {"route": "handoff"}}
            ok_resp = True
        info_out = run_id or last_err
        self._record_audit_log(
            session,
            task_type="chat_autonomous",
            account_id=account_id,
            provider_mode=normalized_mode,
            ok=ok_resp and run_id is not None,
            info=info_out,
            workflow_run_id=run_id,
            attempts=attempts,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        return ok_resp, parsed_res, info_out


_PRICE_FULL_VND_SEP_RE = re.compile(
    r"(?<!\w)\d{1,3}(?:[.,]\d{3})+\s*(?:vnđ|vnd|đ)(?![A-Za-zÀ-Ỹà-ỹ0-9])",
    re.IGNORECASE,
)
_PRICE_FULL_VND_PLAIN_RE = re.compile(
    r"(?<!\w)\d{6,9}\s*(?:vnđ|vnd|đ)(?![A-Za-zÀ-Ỹà-ỹ0-9])",
    re.IGNORECASE,
)
_PRICE_MILLION_RE = re.compile(
    r"(?<!\w)\d{1,3}(?:[.,]\d{1,3})?\s*(?:triệu|trieu|tr|củ)(?:\s*\d{1,2})?(?![A-Za-zÀ-Ỹà-ỹ0-9])",
    re.IGNORECASE,
)
_PRICE_HUNDRED_K_RE = re.compile(
    r"(?<!\w)\d{3,4}\s*k(?![A-Za-zÀ-Ỹà-ỹ0-9])",
    re.IGNORECASE,
)


def strip_historical_prices(text: str) -> str:
    """
    Strip historical VND / million / hundred-k price strings from KB text without leaving
    price fragments behind and without stripping hardware specs (RAM/SSD/CPU/display).
    """
    cleaned = _PRICE_FULL_VND_SEP_RE.sub("[CATALOG_PRICE]", text or "")
    cleaned = _PRICE_FULL_VND_PLAIN_RE.sub("[CATALOG_PRICE]", cleaned)
    cleaned = _PRICE_MILLION_RE.sub("[CATALOG_PRICE]", cleaned)
    cleaned = _PRICE_HUNDRED_K_RE.sub("[CATALOG_PRICE]", cleaned)
    return cleaned


def process_pancake_chat_export_for_kb(
    conversations: list[dict[str, Any]],
    train_ratio: float = 0.70,
) -> dict[str, Any]:
    """
    06-ai-and-chat-learning.md §3 (FR-09 & PoC-5):
    Pipeline to process Pancake chat export / text history:
    1. Redact all PII (`[PHONE]`, `[ADDRESS]`, `[BANK]`).
    2. Strip out historical prices and outdated promotions so AI never learns stale prices from KB.
    3. Split 70/30 by `conversation_id` (deterministic hash split) to prevent data leakage into Eval Set.
    """
    kb_train_docs: list[dict[str, Any]] = []
    eval_set_docs: list[dict[str, Any]] = []

    for conv in conversations:
        conv_id = str(conv.get("conversation_id") or uuid.uuid4().hex)
        messages = conv.get("messages") or []
        cleaned_turns: list[dict[str, str]] = []

        for m in messages:
            role = str(m.get("sender") or "customer")
            raw_text = str(m.get("text") or "")
            redacted = redact_pii(raw_text)
            # Strip old prices from knowledge base text
            de_priced = strip_historical_prices(redacted)
            cleaned_turns.append({"sender": role, "text": de_priced})

        doc = {
            "conversation_id": conv_id,
            "turns": cleaned_turns,
            "kb_version": "kb_v1.0",
        }

        # Deterministic 70/30 split by conversation_id
        bucket = int(hashlib.md5(conv_id.encode("utf-8")).hexdigest()[:8], 16) % 100
        if bucket < int(train_ratio * 100):
            kb_train_docs.append(doc)
        else:
            eval_set_docs.append(doc)

    return {
        "total_conversations": len(conversations),
        "kb_train_count": len(kb_train_docs),
        "eval_set_count": len(eval_set_docs),
        "kb_train_docs": kb_train_docs,
        "eval_set_docs": eval_set_docs,
    }
