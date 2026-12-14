"""Feature #6: Semantic Vector Memory (Pancake KB) — PII-redacted retrieval of CitiLap sales wisdom."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.ai.client import process_pancake_chat_export_for_kb, redact_pii, strip_historical_prices
from app.core.models import KBExample, utcnow

EDIT_REASONS = ("Giọng điệu", "Rút gọn", "Hiểu sai nhu cầu", "Sai dữ kiện", "Hỏi lại điều đã rõ")


MAX_KB_CONVERSATIONS_PER_BATCH = 200
MAX_KB_MESSAGES_PER_CONVERSATION = 200
MAX_KB_MESSAGE_LENGTH = 4000
MAX_KB_CONVERSATION_ID_LENGTH = 128


class _KBMessageInput(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    sender: StrictStr = Field(min_length=1, max_length=64)
    text: StrictStr = Field(max_length=MAX_KB_MESSAGE_LENGTH)


class _KBConversationInput(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    conversation_id: StrictStr | None = Field(default=None, max_length=MAX_KB_CONVERSATION_ID_LENGTH)
    messages: list[_KBMessageInput] = Field(min_length=1, max_length=MAX_KB_MESSAGES_PER_CONVERSATION)


def _validate_kb_batch(conversations: Any) -> list[dict[str, Any]]:
    """
    Validate entire nested Pancake KB batch and size bounds BEFORE any DB write.
    Never echoes raw user text or PII in validation errors.
    """
    if not isinstance(conversations, list) or len(conversations) == 0:
        raise ValueError("INVALID_KB_PAYLOAD:conversations_must_be_non_empty_list")
    if len(conversations) > MAX_KB_CONVERSATIONS_PER_BATCH:
        raise ValueError(
            f"INVALID_KB_PAYLOAD:batch_exceeds_limit({MAX_KB_CONVERSATIONS_PER_BATCH})"
        )

    validated: list[dict[str, Any]] = []
    for idx, raw_conv in enumerate(conversations):
        if not isinstance(raw_conv, dict):
            raise ValueError(f"INVALID_KB_PAYLOAD:conversation[{idx}]_not_object")
        try:
            parsed = _KBConversationInput.model_validate(raw_conv)
        except ValidationError as exc:
            errs = exc.errors()
            loc = ".".join(str(p) for p in errs[0]["loc"]) if errs else ""
            err_type = str(errs[0]["type"]) if errs else "validation_error"
            raise ValueError(
                f"INVALID_KB_PAYLOAD:conversation[{idx}].{loc}:{err_type}"
            ) from exc

        msgs_dump = [{"sender": m.sender.strip(), "text": m.text} for m in parsed.messages]
        raw_cid = (parsed.conversation_id or "").strip()
        if not raw_cid:
            # Deterministic anonymous conversation ID so re-ingesting same payload deduplicates cleanly
            cid_digest = hashlib.sha256(
                json.dumps(msgs_dump, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()[:16]
            raw_cid = f"anon_{cid_digest}"
        validated.append({"conversation_id": raw_cid, "messages": msgs_dump})

    return validated

CATEGORY_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("OBJECTION_PRICE", ("đắt", "rẻ hơn", "bớt", "giảm giá", "fix", "mắc", "chát")),
    ("OBJECTION_BATTERY", ("pin", "chai", "sạc", "mấy tiếng")),
    ("OBJECTION_SHIPPING", ("ship", "cod", "tỉnh", "kiểm hàng", "giao hàng", "bảo hành")),
    ("CLOSING", ("chốt", "đặt cọc", "chuyển khoản", "qua shop", "địa chỉ", "ship luôn")),
    ("CONSULTATION", ("học", "kế toán", "đồ họa", "gaming", "code", "văn phòng", "tư vấn")),
]


def _tokenize_vi(text: str) -> list[str]:
    clean = re.sub(r"[^\w\sà-ỹÀ-Ỹ]", " ", (text or "").lower())
    words = [w for w in clean.split() if len(w) >= 2]
    bigrams = [f"{words[i]}_{words[i + 1]}" for i in range(len(words) - 1)]
    return words + bigrams


def _build_sparse_vector(text: str) -> dict[str, float]:
    tokens = _tokenize_vi(text)
    if not tokens:
        return {}
    counts = Counter(tokens)
    norm = math.sqrt(sum(v * v for v in counts.values())) or 1.0
    return {k: round(v / norm, 4) for k, v in counts.most_common(80)}


def _cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    common = set(vec_a.keys()) & set(vec_b.keys())
    if not common:
        return 0.0
    return sum(vec_a[k] * vec_b[k] for k in common)


def _classify_category(text: str) -> str:
    lower = (text or "").lower()
    for cat, kws in CATEGORY_PATTERNS:
        if any(k in lower for k in kws):
            return cat
    return "GENERAL"


def ingest_pancake_conversations_to_kb(
    db: Session,
    *,
    conversations: Any,
    persona_id: str = "ALL",
    approved_by: str = "owner_ui",
    edit_reason: str = "",
    train_ratio: float = 1.0,
) -> dict[str, Any]:
    """
    Validate full nested batch + size bounds, run PII redaction + full VND price stripping,
    and store deduplicated Q&A pairs into `kb_examples` with sparse token cosine vectors.
    """
    clean_convs = _validate_kb_batch(conversations)
    clean_persona = (persona_id or "ALL").strip()[:32] or "ALL"

    pipeline_res = process_pancake_chat_export_for_kb(clean_convs, train_ratio=train_ratio)
    train_convs = pipeline_res.get("kb_train_docs") or []

    # Prepare all candidate rows in memory BEFORE any DB write, deduplicating within the batch
    prepared_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    skipped_duplicates = 0
    now = utcnow()

    for conv in train_convs:
        conv_id = str(conv.get("conversation_id") or "")
        msgs = conv.get("turns") or conv.get("messages") or []
        for idx in range(len(msgs) - 1):
            cur = msgs[idx]
            nxt = msgs[idx + 1]
            cur_sender = str(cur.get("sender") or "").lower()
            nxt_sender = str(nxt.get("sender") or "").lower()
            if cur_sender in ("customer", "user", "khach") and nxt_sender in ("sale", "staff", "shop", "agent"):
                q_txt = strip_historical_prices(redact_pii(str(cur.get("text") or "").strip()))
                a_txt = strip_historical_prices(redact_pii(str(nxt.get("text") or "").strip()))
                if not q_txt or not a_txt:
                    continue

                pair_hash = hashlib.sha256(
                    f"{clean_persona}|{conv_id}|{q_txt}|{a_txt}".encode("utf-8")
                ).hexdigest()[:24]
                kb_id = f"kb_{pair_hash}"
                if kb_id in seen_ids:
                    skipped_duplicates += 1
                    continue
                seen_ids.add(kb_id)

                vec = _build_sparse_vector(f"{q_txt} {a_txt}")
                kws = list(Counter(_tokenize_vi(q_txt)).keys())[:10]
                if approved_by == "owner_inbox_confirmed" and edit_reason in EDIT_REASONS:
                    kws.append("edit:" + edit_reason)
                prepared_rows.append(
                    {
                        "id": kb_id,
                        "category": _classify_category(q_txt),
                        "customer_question": q_txt,
                        "sale_answer": a_txt,
                        "persona_id": clean_persona,
                        "keywords_json": json.dumps(kws, ensure_ascii=False),
                        "embedding_json": json.dumps(vec, ensure_ascii=False),
                        "approved_by": approved_by,
                        "is_approved": True,
                        "usage_count": 0,
                        "created_at": now,
                    }
                )

    added = 0
    if prepared_rows:
        dialect_name = db.get_bind().dialect.name
        try:
            for row_values in prepared_rows:
                stmt: Any
                if dialect_name == "postgresql":
                    stmt = (
                        pg_insert(KBExample)
                        .values(**row_values)
                        .on_conflict_do_nothing(index_elements=["id"])
                    )
                elif dialect_name == "sqlite":
                    stmt = (
                        sqlite_insert(KBExample)
                        .values(**row_values)
                        .on_conflict_do_nothing(index_elements=["id"])
                    )
                else:
                    raise NotImplementedError(
                        f"Unsupported database dialect for atomic KB dedup: {dialect_name}"
                    )
                res = cast(CursorResult[Any], db.execute(stmt))
                if (res.rowcount or 0) == 1:
                    added += 1
                else:
                    skipped_duplicates += 1
            db.commit()
        except Exception:
            db.rollback()
            raise

    return {
        "ok": True,
        "total_conversations": pipeline_res["total_conversations"],
        "kb_train_count": pipeline_res["kb_train_count"],
        "eval_set_count": pipeline_res["eval_set_count"],
        "kb_examples_added": added,
        "skipped_duplicates": skipped_duplicates,
    }


def prepare_chat_lesson(value: Any, persona: str) -> dict[str, str] | None:
    """Only abstract, reviewable advice. No transcript, contact details, offers or private instructions."""
    from app.brain.learner import injection_in_output, scrub_for_second_brain, secret_hits

    if not isinstance(value, dict) or not persona or persona == "ALL" or len(persona) > 32:
        return None
    lesson = {"persona": persona}
    for key in ("situation", "guidance"):
        raw = value.get(key)
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 240:
            return None
        text = " ".join(raw.split())
        if (secret_hits(text) or injection_in_output(text) or scrub_for_second_brain(text) != text
                or re.search(r"[\d@<>\[\]]|https?://|www\.", text, re.I)):
            return None
        lesson[key] = text
    return lesson


def stage_chat_lesson(db: Session, lesson: dict[str, str], source_id: str) -> None:
    """Quarantine suggestions until approved. Repeated proposals cannot undo a revocation."""
    situation, guidance, persona = lesson["situation"], lesson["guidance"], lesson["persona"]
    key = hashlib.sha256(f"{persona}|{situation}|{guidance}".casefold().encode()).hexdigest()[:40]
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(KBExample).values(
        id="chat_" + key, persona_id=persona, category="CHAT_LESSON", is_approved=False,
        customer_question=situation, sale_answer=guidance,
        keywords_json=json.dumps([hashlib.sha256(source_id.encode()).hexdigest()]),
        embedding_json=json.dumps(_build_sparse_vector(situation + " " + guidance)),
    ).on_conflict_do_nothing(index_elements=["id"]))


def retrieve_similar_kb_examples(
    db: Session,
    *,
    query_text: str,
    category: str | None = None,
    persona_id: str | None = None,
    top_k: int = 3,
    min_similarity: float = 0.05,
    record_usage: bool = True,
    offset: int = 0,
    example_id: str | None = None,
    require_source: bool = False,
) -> list[dict[str, Any]]:
    """
    Sparse-token cosine-similarity retrieval over approved CitiLap KB examples.
    - Enforces `is_approved == True` and optional `persona_id` scope (`persona_id` or `"ALL"`).
    - Re-applies PII redaction and historical price stripping at the read boundary so legacy
      KB rows can never leak PII or stale prices into prompts.
    - When `record_usage=False`, performs pure read-only retrieval and NEVER commits the session.
    """
    q_vec = _build_sparse_vector(query_text)
    if not q_vec and not example_id:
        return []
    if not inspect(db.connection()).has_table(KBExample.__tablename__):
        if require_source:
            raise LookupError("KB_UNAVAILABLE")
        return []

    safe_top_k = max(1, min(10, int(top_k)))
    query = db.query(KBExample).filter(KBExample.is_approved.is_(True))
    if category and category.strip():
        query = query.filter(KBExample.category == category.strip().upper())
    if persona_id and persona_id.strip():
        clean_persona = persona_id.strip()
        query = query.filter(KBExample.persona_id.in_([clean_persona, "ALL"]))
    if example_id:
        query = query.filter(KBExample.id == example_id)
    rows = query.all()

    scored: list[tuple[float, KBExample]] = []
    for row in rows:
        try:
            r_vec = json.loads(row.embedding_json or "{}")
        except Exception:
            r_vec = _build_sparse_vector(f"{row.customer_question} {row.sale_answer}")
        sim = _cosine_similarity(q_vec, r_vec)
        if example_id or sim >= min_similarity:
            scored.append((sim, row))

    scored.sort(key=lambda pair: (pair[0], pair[1].id), reverse=True)
    top = scored[offset:offset + safe_top_k]
    results: list[dict[str, Any]] = []
    for sim, row in top:
        if record_usage:
            row.usage_count = (row.usage_count or 0) + 1
        safe_q = strip_historical_prices(redact_pii(row.customer_question or ""))[:300]
        safe_a = strip_historical_prices(redact_pii(row.sale_answer or ""))[:300]
        reason = next((r for r in EDIT_REASONS if json.dumps("edit:" + r, ensure_ascii=False)
                       in (row.keywords_json or "")), None) if row.approved_by == "owner_inbox_confirmed" else None
        results.append(
            {
                "id": row.id,
                "edit_reason": reason,
                "category": row.category,
                "similarity": round(sim, 3),
                "source": "owner_inbox_confirmed" if row.approved_by == "owner_inbox_confirmed" else "approved_kb",
                "created_at": row.created_at.isoformat(),
                "customer_question": safe_q,
                "sale_answer": safe_a,
                "persona_id": row.persona_id,
                "usage_count": row.usage_count,
            }
        )
    if top and record_usage:
        db.commit()
    return results


def diagnose_kb_retrieval(
    db: Session,
    *,
    query_text: str,
    category: str | None = None,
    persona_id: str | None = None,
    top_k: int = 5,
    min_similarity: float = 0.05,
    expected_text: str | None = None,
) -> dict[str, Any]:
    """
    ChatbotX-inspired RAG / KB Retrieval Diagnostics (`packages/ai/src/server/knowledge-search.ts`).
    Pure read-only diagnostic search returning:
    - `diagnosis`: `ok` | `empty_query` | `no_ready_examples` | `all_below_threshold` | `no_matches`
    - `results`: ranked hits with `passed_threshold` and `used_by_agent` flags
    - `expected`: verdict (`in_top_results` | `found_but_low_rank` | `not_in_any_example`) when `expected_text` is provided
    - `timings_ms`: `{vectorize, search, total}`
    """
    t0 = time.perf_counter()
    clean_query = (query_text or "").strip()
    safe_top_k = max(1, min(20, int(top_k)))
    safe_threshold = max(0.0, min(1.0, float(min_similarity)))
    clean_expected = (expected_text or "").strip() or None

    q_vec = _build_sparse_vector(clean_query)
    t_vec = time.perf_counter()

    if not q_vec:
        return {
            "ok": True,
            "query": clean_query,
            "diagnosis": "empty_query",
            "total_approved_examples": 0,
            "applied_config": {
                "top_k": safe_top_k,
                "min_similarity": safe_threshold,
                "category": category or None,
                "persona_id": persona_id or None,
            },
            "results": [],
            "expected": None,
            "timings_ms": {
                "vectorize": round((t_vec - t0) * 1000, 2),
                "search": 0.0,
                "total": round((t_vec - t0) * 1000, 2),
            },
        }

    if not inspect(db.connection()).has_table(KBExample.__tablename__):
        return {
            "ok": True,
            "query": clean_query,
            "diagnosis": "no_ready_examples",
            "total_approved_examples": 0,
            "applied_config": {
                "top_k": safe_top_k,
                "min_similarity": safe_threshold,
                "category": category or None,
                "persona_id": persona_id or None,
            },
            "results": [],
            "expected": None,
            "timings_ms": {
                "vectorize": round((t_vec - t0) * 1000, 2),
                "search": 0.0,
                "total": round((time.perf_counter() - t0) * 1000, 2),
            },
        }

    query = db.query(KBExample).filter(KBExample.is_approved.is_(True))
    if category and category.strip():
        query = query.filter(KBExample.category == category.strip().upper())
    if persona_id and persona_id.strip():
        clean_persona = persona_id.strip()
        query = query.filter(KBExample.persona_id.in_([clean_persona, "ALL"]))
    rows = query.all()

    if not rows:
        t_end = time.perf_counter()
        return {
            "ok": True,
            "query": clean_query,
            "diagnosis": "no_ready_examples",
            "total_approved_examples": 0,
            "applied_config": {
                "top_k": safe_top_k,
                "min_similarity": safe_threshold,
                "category": category or None,
                "persona_id": persona_id or None,
            },
            "results": [],
            "expected": (
                {"expected_text": clean_expected, "verdict": "not_in_any_example", "matches": []}
                if clean_expected
                else None
            ),
            "timings_ms": {
                "vectorize": round((t_vec - t0) * 1000, 2),
                "search": round((t_end - t_vec) * 1000, 2),
                "total": round((t_end - t0) * 1000, 2),
            },
        }

    all_scored: list[tuple[float, KBExample]] = []
    for row in rows:
        try:
            r_vec = json.loads(row.embedding_json or "{}")
        except Exception:
            r_vec = _build_sparse_vector(f"{row.customer_question} {row.sale_answer}")
        sim = _cosine_similarity(q_vec, r_vec)
        all_scored.append((sim, row))

    all_scored.sort(key=lambda pair: (pair[0], pair[1].id), reverse=True)
    positive_scored = [pair for pair in all_scored if pair[0] > 0.0]
    passed_scored = [pair for pair in positive_scored if pair[0] >= safe_threshold]

    if not positive_scored:
        diagnosis = "no_matches"
    elif not passed_scored:
        diagnosis = "all_below_threshold"
    else:
        diagnosis = "ok"

    results: list[dict[str, Any]] = []
    for rank_idx, (sim, row) in enumerate(positive_scored[:safe_top_k], start=1):
        passed = sim >= safe_threshold
        safe_q = strip_historical_prices(redact_pii(row.customer_question or ""))[:300]
        safe_a = strip_historical_prices(redact_pii(row.sale_answer or ""))[:300]
        results.append(
            {
                "rank": rank_idx,
                "id": row.id,
                "category": row.category,
                "similarity": round(sim, 4),
                "passed_threshold": passed,
                "used_by_agent": passed and rank_idx <= 3,
                "customer_question": safe_q,
                "sale_answer": safe_a,
                "persona_id": row.persona_id,
                "usage_count": row.usage_count or 0,
            }
        )

    expected_block: dict[str, Any] | None = None
    if clean_expected:
        needle = clean_expected.lower()
        exp_matches: list[dict[str, Any]] = []
        best_rank: int | None = None
        for idx, (sim, row) in enumerate(all_scored, start=1):
            hay = f"{row.customer_question or ''} {row.sale_answer or ''}".lower()
            if needle in hay:
                rank_val = idx if sim > 0.0 else None
                if rank_val is not None and (best_rank is None or rank_val < best_rank):
                    best_rank = rank_val
                exp_matches.append(
                    {
                        "id": row.id,
                        "category": row.category,
                        "similarity": round(sim, 4),
                        "rank": rank_val,
                        "passed_threshold": sim >= safe_threshold,
                    }
                )
        if not exp_matches:
            verdict = "not_in_any_example"
        elif best_rank is not None and best_rank <= safe_top_k and any(
            m["passed_threshold"] and m["rank"] is not None and m["rank"] <= safe_top_k
            for m in exp_matches
        ):
            verdict = "in_top_results"
        else:
            verdict = "found_but_low_rank"
        expected_block = {
            "expected_text": clean_expected,
            "verdict": verdict,
            "matches": exp_matches[:5],
        }

    t_end = time.perf_counter()
    return {
        "ok": True,
        "query": clean_query,
        "diagnosis": diagnosis,
        "total_approved_examples": len(rows),
        "applied_config": {
            "top_k": safe_top_k,
            "min_similarity": safe_threshold,
            "category": category or None,
            "persona_id": persona_id or None,
        },
        "results": results,
        "expected": expected_block,
        "timings_ms": {
            "vectorize": round((t_vec - t0) * 1000, 2),
            "search": round((t_end - t_vec) * 1000, 2),
            "total": round((t_end - t0) * 1000, 2),
        },
    }
