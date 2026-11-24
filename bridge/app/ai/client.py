"""Hard Eligibility Filter, PII Redaction, 9Router & Dify Workflow Stateless Client (02-workflows.md & 06-ai-and-chat-learning.md)."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter, CatalogItem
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


def redact_pii(text: str) -> str:
    """Replace phone numbers, bank accounts, and explicit street addresses with [PHONE], [BANK], [ADDRESS]."""
    if not text:
        return ""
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


def _rank_catalog_for_customer_text(
    customer_text: str,
    catalog_items: list[CatalogItem],
) -> list[CatalogItem]:
    """Float catalog items whose model/specs match tokens in `customer_text` (e.g. 'R9000P', '2024', 'Legion') to the top."""
    if not customer_text or not catalog_items:
        return list(catalog_items)
    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]{2,}", customer_text.lower())
        if tok not in {"em", "anh", "chi", "can", "gap", "mua", "tim", "may", "laptop", "chiec", "mau", "trang", "den", "nay", "hom", "ngay", "lay", "gia", "tam", "cho", "hoi", "voi", "nha", "nhe", "hn", "hcm", "sg"}
    ]
    if not tokens:
        return list(catalog_items)

    def _score_item(it: CatalogItem) -> tuple[int, int]:
        hay = f"{it.model_name} {it.specs_summary} {it.sku}".lower()
        hits = sum(2 if len(tok) >= 4 else 1 for tok in tokens if tok in hay)
        return (-hits, 0)

    ranked = sorted(catalog_items, key=_score_item)
    return ranked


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


SUPPORTED_AI_PROVIDER_MODES = ("direct_9router", "dify_workflow", "heuristic_fallback")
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

    def _make_http_client(self) -> httpx.Client:
        if self.http_transport is not None:
            return httpx.Client(timeout=settings.ai_timeout_seconds, transport=self.http_transport)
        return httpx.Client(timeout=settings.ai_timeout_seconds)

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
    ) -> dict[str, Any]:
        """06-ai-and-chat-learning.md §1.1 Request Contract (with PII redaction + Second Brain grounding)."""
        if isinstance(post_or_messages, str):
            redacted_msgs = [redact_pii(post_or_messages)]
            query_text = post_or_messages
        else:
            redacted_msgs = [redact_pii(m) for m in post_or_messages[-10:]]
            query_text = " ".join(post_or_messages[-3:])

        ranked_items = _rank_catalog_for_customer_text(query_text, catalog_items)
        catalog_snap = [
            {
                "sku": it.sku,
                "model_name": it.model_name,
                "specs": it.specs_summary,
                "price_vnd": it.price_vnd,
                "warranty_note": it.warranty_note,
                "battery_test": it.battery_test,
            }
            for it in ranked_items[:8]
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
        if not posts or settings.ai_provider_mode != "direct_9router":
            return {}

        decisions: dict[str, dict[str, Any]] = {}
        chunk_size = 20
        client = http_client or httpx.Client(timeout=settings.ai_timeout_seconds)
        own_client = http_client is None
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

        try:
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
                last_err: str | None = None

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
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "batch_size": len(sanitized_list),
                }
                self._record_audit_log(
                    session,
                    task_type="batch_classify",
                    account_id=account_id,
                    provider_mode="direct_9router",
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
        finally:
            if own_client:
                client.close()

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
        billable = provider_mode in ("dify_workflow", "direct_9router") and len(attempts) > 0
        offline = provider_mode == "heuristic_fallback"
        usage_status, usage_complete, known_in, known_out, missing_attempts = _aggregate_attempt_usage(
            attempts,
            billable=billable,
        )
        safe_code = _safe_result_code(ok, info)
        final_model = attempts[-1]["model"] if attempts else None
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
        details: dict[str, Any] = {
            "provider_mode": provider_mode,
            "billable": billable,
            "offline": offline,
            "usage_status": usage_status,
            "usage_complete": usage_complete,
            "tokens_in": column_tokens_in,
            "tokens_out": column_tokens_out,
            "known_tokens_in": known_in,
            "known_tokens_out": known_out,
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

        budget_hint = extract_verified_customer_budget_vnd(customer_text)
        sellable_items = catalog_adapter.get_sellable_items(budget_vnd=budget_hint, limit=8)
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
            with self._make_http_client() as client:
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
        prompt = (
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
            "Hard Safety Rules:\n"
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
                with self._make_http_client() as client:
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
