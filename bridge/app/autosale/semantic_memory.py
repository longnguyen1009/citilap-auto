"""Feature #6: Semantic Vector Memory (Pancake KB) — PII-redacted retrieval of CitiLap sales wisdom."""
from __future__ import annotations

import json
import math
import re
import uuid
from collections import Counter
from typing import Any

from sqlalchemy.orm import Session

from app.ai.client import process_pancake_chat_export_for_kb, redact_pii
from app.core.models import KBExample, utcnow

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
    conversations: list[dict[str, Any]],
    persona_id: str = "ALL",
    approved_by: str = "owner_ui",
    train_ratio: float = 1.0,
) -> dict[str, Any]:
    """
    Run PII redaction + price stripping, then store Q&A pairs into `kb_examples`
    with sparse semantic vectors ready for fast cosine retrieval (and pgvector upgrade).
    """
    pipeline_res = process_pancake_chat_export_for_kb(conversations, train_ratio=train_ratio)
    train_convs = pipeline_res.get("kb_train_docs") or []
    added = 0

    for conv in train_convs:
        msgs = conv.get("turns") or conv.get("messages") or []
        for idx in range(len(msgs) - 1):
            cur = msgs[idx]
            nxt = msgs[idx + 1]
            cur_sender = str(cur.get("sender") or "").lower()
            nxt_sender = str(nxt.get("sender") or "").lower()
            if cur_sender in ("customer", "user", "khach") and nxt_sender in ("sale", "staff", "shop", "agent"):
                q_txt = redact_pii(str(cur.get("text") or "").strip())
                a_txt = redact_pii(str(nxt.get("text") or "").strip())
                if not q_txt or not a_txt:
                    continue
                vec = _build_sparse_vector(f"{q_txt} {a_txt}")
                kws = list(Counter(_tokenize_vi(q_txt)).keys())[:10]
                row = KBExample(
                    id=f"kb_{uuid.uuid4().hex[:10]}",
                    category=_classify_category(q_txt),
                    customer_question=q_txt,
                    sale_answer=a_txt,
                    persona_id=persona_id,
                    keywords_json=json.dumps(kws, ensure_ascii=False),
                    embedding_json=json.dumps(vec, ensure_ascii=False),
                    approved_by=approved_by,
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                )
                db.add(row)
                added += 1

    if added:
        db.commit()

    return {
        "ok": True,
        "total_conversations": pipeline_res["total_conversations"],
        "kb_train_count": pipeline_res["kb_train_count"],
        "eval_set_count": pipeline_res["eval_set_count"],
        "kb_examples_added": added,
    }


def retrieve_similar_kb_examples(
    db: Session,
    *,
    query_text: str,
    category: str | None = None,
    top_k: int = 3,
    min_similarity: float = 0.05,
) -> list[dict[str, Any]]:
    """Cosine-similarity semantic search over approved CitiLap KB examples."""
    q_vec = _build_sparse_vector(query_text)
    if not q_vec:
        return []

    query = db.query(KBExample).filter(KBExample.is_approved.is_(True))
    if category and category.strip():
        query = query.filter(KBExample.category == category.strip().upper())
    rows = query.all()

    scored: list[tuple[float, KBExample]] = []
    for row in rows:
        try:
            r_vec = json.loads(row.embedding_json or "{}")
        except Exception:
            r_vec = _build_sparse_vector(f"{row.customer_question} {row.sale_answer}")
        sim = _cosine_similarity(q_vec, r_vec)
        if sim >= min_similarity:
            scored.append((sim, row))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    top = scored[:top_k]
    results: list[dict[str, Any]] = []
    for sim, row in top:
        row.usage_count = (row.usage_count or 0) + 1
        results.append(
            {
                "id": row.id,
                "category": row.category,
                "similarity": round(sim, 3),
                "customer_question": row.customer_question,
                "sale_answer": row.sale_answer,
                "persona_id": row.persona_id,
                "usage_count": row.usage_count,
            }
        )
    if top:
        db.commit()
    return results
