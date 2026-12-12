"""Self-Reasoning & Chat-Reading Second Brain Agent for CitiLap Auto.

Turns CitiLap's Second Brain from a passive Markdown vault into an active, incremental
chat-reading reasoning engine:

1. **Incremental Chat Reader** (`collect_unread_chat_episodes`):
   - Reads conversations prioritized by `WON` / `LOST` / `QUALIFIED` and recency,
     using per-conversation cursors persisted in `memory/_reasoning_state.json`.
   - Anti-self-poisoning (Javis OS #2161): skips pure AI monologues with no customer
     or human-Sale messages.
   - Truth Guardrail + Security: strips PII, raw VND laptop prices (`scrub_for_second_brain`),
     secrets (`secret_hits`), and defangs prompt injections (`sanitize_source`) BEFORE any
     reasoning or file write.

2. **Self-Reasoning Synthesis** (`reason_over_chat_episodes`):
   - Online (`direct_9router`): LLM emits structured JSON hypotheses, objection/closing
     playbooks, contradictions against `MEMORY.md`, open questions, and skill proposals.
   - Offline fallback: deterministic Vietnamese sales analyzer clustering objections
     (price, battery, warranty, COD/ship, installment, trade-in, student/office, gaming/CAD),
     comparing `WON` vs `LOST` signals, extracting human-takeover winning tactics when a
     human Sale stepped in after AI, and detecting knowledge gaps against the Vault.

3. **Trusted Atomic Promoter + Git Safety Net** (`run_chat_reasoning_cycle`):
   - Validates every generated hypothesis/playbook with `injection_in_output` and `secret_hits`.
   - Under `BrainLock`, writes timestamped synthesis (`wiki/Suy-luan-Tu-dong-*.md`),
     living objection playbook (`wiki/Ban-do-Phan-doi-Khach-hang.md`), high-confidence facts
     (`memory/facts/*.md` + `memory/MEMORY.md`), open questions (`wiki/_open-questions.md`),
     and `memory/_reasoning_log.md` + `memory/_reasoning_state.json`, committing atomically
     with `learn: brain-reason (...)` so 1-tap `revert_last_learn` reverts cleanly.
   - Persists audit metrics in `BrainReasoningEpisode` (`brain_reasoning_episodes`).

4. **Grounded Q&A** (`ask_brain_with_reasoning`):
   - Answers owner/agent questions grounded in `search_brain`, `MEMORY.md`, recent
     `BrainReasoningEpisode` insights, and `retrieve_similar_kb_examples`, citing `[[wikilink]]`
     sources and refusing to fabricate laptop prices.
"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.brain.git_brain import BrainLock, commit_paths, ensure_git_repo, is_git_checkout
from app.brain.graph_builder import invalidate_graph_cache
from app.brain.learner import (
    _append_learn_log,
    _append_open_question,
    _extract_json,
    _merge_memory_index,
    _merge_wiki_index_and_log,
    get_learn_config,
    injection_in_output,
    sanitize_source,
    scrub_for_second_brain,
    secret_hits,
    slugify,
)
from app.brain.skills import render_frontmatter
from app.brain.vault import (
    atomic_write_text,
    invalidate_vault_cache,
    normalize_search_text,
    read_memory_index,
    search_brain,
)
from app.config import settings
from app.core.models import (
    BrainReasoningEpisode,
    Conversation,
    Message,
    SenderOrigin,
    utcnow,
)

STATE_REL_PATH = "memory/_reasoning_state.json"
OBJECTION_PLAYBOOK_REL_PATH = "wiki/Ban-do-Phan-doi-Khach-hang.md"
REASONING_LOG_REL_PATH = "memory/_reasoning_log.md"

_TOPIC_TAXONOMY: tuple[tuple[str, str, tuple[str, ...], str, tuple[str, ...]], ...] = (
    (
        "phan_doi_gia",
        "Giá & Ngân sách",
        ("dat", "cao qua", "hoi cao", "gia cao", "re hon", "giam gia", "bot chut", "mac qua", "ngan sach", "tam gia"),
        "Định vị giá trị máy tuyển chọn + test pin/màn hình minh bạch + gợi ý mã cùng tầm giá trong kho.",
        ("Xu-ly-Phan-doi-Gia", "Chinh-sach-Bao-hanh-CitiLap"),
    ),
    (
        "pin_va_ngoai_hinh",
        "Pin & Ngoại hình máy cũ",
        ("pin", "chai", "sac", "may cu", "xuoc", "nguyen zin", "bung may"),
        "Cam kết báo đúng % pin thực tế & tình trạng nguyên zin, hỗ trợ quay video cận máy trước khi chốt.",
        ("Chinh-sach-Bao-hanh-CitiLap",),
    ),
    (
        "bao_hanh_doi_tra",
        "Bảo hành & Đổi trả",
        ("bao hanh", "doi tra", "loi", "1 doi 1", "bao test", "hau mai"),
        "Nhấn mạnh gói bảo hành rõ ràng, bao test đổi máy nhanh và vệ sinh/keo tản nhiệt định kỳ.",
        ("Chinh-sach-Bao-hanh-CitiLap",),
    ),
    (
        "ship_cod_tinh",
        "Ship COD tỉnh & Kiểm máy",
        ("ship", "cod", "tinh", "dong kiem", "giao hang", "xa", "nhan may"),
        "Giải thích quy trình ship COD toàn quốc cho đồng kiểm, bật máy test kỹ trước khi thanh toán.",
        ("Chinh-sach-Bao-hanh-CitiLap",),
    ),
    (
        "tra_gop",
        "Trả góp & Thanh toán",
        ("tra gop", "gop", "the tin dung", "cccd", "duyet ho so", "tra truoc"),
        "Hướng dẫn phương án trả góp minh bạch (công cụ /installment chuẩn xác), báo trước điều kiện hồ sơ.",
        ("Xu-ly-Phan-doi-Gia",),
    ),
    (
        "thu_cu_doi_moi",
        "Thu cũ đổi mới",
        ("thu cu", "len doi", "doi may", "bu tru", "trade"),
        "Mời khách gửi cấu hình/tình trạng máy cũ để định giá thu cũ bù trừ minh bạch.",
        ("Xu-ly-Phan-doi-Gia",),
    ),
    (
        "nhu_cau_sinh_vien_van_phong",
        "Nhu cầu Sinh viên & Văn phòng",
        ("sinh vien", "van phong", "ke toan", "excel", "word", "hoc tap", "mong nhe", "latitude", "thinkpad"),
        "Ưu tiên dòng máy bền bỉ, bàn phím gõ sướng, pin ổn định, trọng lượng gọn nhẹ dễ mang đi học/làm.",
        ("Kich-ban-Tu-van-Sinh-vien",),
    ),
    (
        "nhu_cau_gaming_do_hoa",
        "Nhu cầu Gaming & Đồ họa",
        ("gaming", "do hoa", "render", "cad", "premiere", "rtx", "card roi", "legion", "zbook", "precision"),
        "Tư vấn tập trung vào tản nhiệt, card rời VRAM, độ phủ màu màn hình và khả năng nâng cấp RAM/SSD.",
        ("Chinh-sach-Bao-hanh-CitiLap",),
    ),
)


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_episode_table(db: Session) -> bool:
    try:
        return bool(inspect(db.connection()).has_table(BrainReasoningEpisode.__tablename__))
    except Exception:
        return False


def get_reasoning_state(brain_root: Path) -> dict[str, Any]:
    """Load incremental chat-reading cursor & aggregate counters from `memory/_reasoning_state.json`."""
    default: dict[str, Any] = {
        "conv_cursors": {},
        "total_episodes": 0,
        "total_conversations_read": 0,
        "total_messages_read": 0,
        "last_run_at": "",
        "last_episode_id": "",
    }
    fp = brain_root / STATE_REL_PATH
    if not fp.is_file():
        return default
    try:
        loaded = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            default.update(loaded)
            if not isinstance(default.get("conv_cursors"), dict):
                default["conv_cursors"] = {}
    except Exception:
        pass
    return default


def _save_reasoning_state(brain_root: Path, state: dict[str, Any]) -> None:
    fp = brain_root / STATE_REL_PATH
    atomic_write_text(fp, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _scrub_chat_text(raw: str) -> str:
    """Apply secret check + Truth Guardrail (PII & price scrub) + prompt-injection defang."""
    text = (raw or "").strip()
    if not text:
        return ""
    if secret_hits(text):
        return "[Đã ẩn nội dung nhạy cảm]"
    cleaned = scrub_for_second_brain(text)
    return sanitize_source(cleaned).strip()


# ==================== Stage 1: Incremental Chat Reader ====================


def collect_unread_chat_episodes(
    db: Session,
    brain_root: Path,
    *,
    limit_conversations: int = 20,
    rescan_all: bool = False,
) -> list[dict[str, Any]]:
    """
    Collect unread/updated conversations for the self-reasoning brain.
    Prioritizes WON -> LOST -> QUALIFIED -> recent, skips AI-only monologues,
    and scrubs PII + historical prices + secrets before returning.
    """
    state = get_reasoning_state(brain_root)
    cursors: dict[str, str] = state.get("conv_cursors") or {}

    convs = db.query(Conversation).order_by(Conversation.created_at.desc()).limit(max(50, limit_conversations * 4)).all()
    outcome_rank = {"WON": 0, "LOST": 1, "QUALIFIED": 2}
    convs.sort(
        key=lambda c: (
            outcome_rank.get(str(c.lead_outcome or "").upper(), 3),
            -(c.created_at.timestamp() if c.created_at else 0.0),
        )
    )

    episodes: list[dict[str, Any]] = []
    for conv in convs:
        msgs = (
            db.query(Message)
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.created_at.asc())
            .all()
        )
        if not msgs:
            continue
        last_mid = str(msgs[-1].id)
        if not rescan_all and cursors.get(conv.id) == last_mid:
            continue

        # Anti-self-poisoning (Javis OS #2161): skip pure AI monologues with no customer or human Sale turn
        has_customer = any(m.sender_origin == SenderOrigin.CUSTOMER.value for m in msgs)
        has_human_sale = any(m.sender_origin == SenderOrigin.HUMAN_CHATWOOT.value for m in msgs)
        if not has_customer and not has_human_sale:
            continue

        turns: list[dict[str, str]] = []
        has_ai = False
        for m in msgs[-30:]:
            scrubbed = _scrub_chat_text(m.content_text or "")
            if not scrubbed:
                continue
            if m.sender_origin == SenderOrigin.CUSTOMER.value:
                role = "customer"
            elif m.sender_origin == SenderOrigin.HUMAN_CHATWOOT.value:
                role = "sale"
            else:
                role = "ai"
                has_ai = True
            turns.append({"role": role, "text": scrubbed[:700]})

        if not turns:
            continue

        episodes.append(
            {
                "conversation_id": conv.id,
                "channel_type": str(conv.channel_type or "PERSONAL"),
                "lead_outcome": str(conv.lead_outcome or "").upper() or "OPEN",
                "handoff_state": str(conv.handoff_state or ""),
                "source_tag": str(conv.source_tag or ""),
                "turns": turns,
                "last_message_id": last_mid,
                "has_human_takeover": bool(has_human_sale and has_ai),
                "has_human_sale": has_human_sale,
                "has_customer": has_customer,
                "message_count": len(msgs),
            }
        )
        if len(episodes) >= max(1, int(limit_conversations)):
            break

    return episodes


# ==================== Stage 2: Reasoning Engine (9Router + Offline) ====================


def _reason_via_9router(brain_root: Path, episodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    if settings.ai_provider_mode not in ("direct_9router", "cloud_ai"):
        return None
    if settings.ai_provider_mode == "direct_9router" and not settings.ninerouter_api_key.strip():
        return None
    mem_idx = read_memory_index(brain_root, max_chars=3500)
    compact_eps = [
        {
            "id": ep["conversation_id"],
            "channel": ep["channel_type"],
            "outcome": ep["lead_outcome"],
            "human_takeover": ep["has_human_takeover"],
            "turns": ep["turns"][-12:],
        }
        for ep in episodes[:15]
    ]
    system_prompt = (
        "Bạn là Bộ não Tự Suy Luận (Self-Reasoning Brain Agent) của shop laptop CitiLap. "
        "Nhiệm vụ: đọc các đoạn chat thực tế (đã che PII và giá cũ), đối chiếu với trí nhớ hiện có, "
        "tự suy luận ra nguyên nhân thắng/thua (WON/LOST), điểm yếu của AI khi Sale thật phải can thiệp, "
        "mâu thuẫn với tài liệu cũ, và đề xuất giả thuyết/playbook mới. "
        "TUYỆT ĐỐI KHÔNG bịa giá laptop, KHÔNG lưu SĐT/STK/địa chỉ cá nhân."
    )
    user_prompt = (
        f"MEMORY hiện tại:\n{mem_idx or '(trống)'}\n\n"
        f"HỘI THOẠI MỚI ({len(compact_eps)} cuộc):\n{json.dumps(compact_eps, ensure_ascii=False)}\n\n"
        "Trả về DUY NHẤT JSON hợp lệ theo schema:\n"
        '{"summary":"tóm tắt 1-2 câu",'
        '"hypotheses":[{"slug":"...","title":"...","evidence":"...","confidence":2,"action":"..."}],'
        '"playbooks":[{"topic":"...","customer_signal":"...","winning_tactic":"...","wikilinks":["Chinh-sach-Bao-hanh-CitiLap"]}],'
        '"contradictions":[{"existing_topic":"...","new_evidence":"...","suggestion":"..."}],'
        '"open_questions":[{"question":"...","reason":"..."}],'
        '"skill_proposals":[{"slug":"...","title":"...","description":"...","body":"..."}]}'
    )
    try:
        if settings.ai_provider_mode == "cloud_ai":
            from app.ai.providers import call_cloud_chat_completion

            ok_c, data_c, _meta = call_cloud_chat_completion(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                role="select",
                temperature=0.15,
            )
            if not ok_c or not isinstance(data_c, dict):
                return None
            content = data_c["choices"][0]["message"]["content"]
            parsed = _extract_json(str(content or ""))
            return parsed if isinstance(parsed, dict) else None

        url = f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions"
        with httpx.Client(timeout=min(25.0, float(settings.ai_timeout_seconds))) as client:
            resp = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {settings.ninerouter_api_key.strip()}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": settings.ninerouter_select_model or settings.ninerouter_classify_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.15,
                },
            )
        if resp.status_code != 200:
            return None
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = _extract_json(str(content or ""))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _reason_deterministically(brain_root: Path, episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic offline self-reasoning engine (zero network, 100% reproducible)."""
    topic_stats: dict[str, dict[str, Any]] = {}
    won_count = 0
    lost_count = 0
    takeover_tactics: list[dict[str, str]] = []
    unanswered_questions: list[str] = []

    for ep in episodes:
        outcome = ep["lead_outcome"]
        if outcome == "WON":
            won_count += 1
        elif outcome == "LOST":
            lost_count += 1

        cust_text = " ".join(t["text"] for t in ep["turns"] if t["role"] == "customer")
        sale_turns = [t["text"] for t in ep["turns"] if t["role"] == "sale"]
        norm_cust = normalize_search_text(cust_text)

        for slug, label, kws, default_tactic, wikilinks in _TOPIC_TAXONOMY:
            if any(k in norm_cust for k in kws):
                st = topic_stats.setdefault(
                    slug,
                    {
                        "label": label,
                        "total": 0,
                        "won": 0,
                        "lost": 0,
                        "default_tactic": default_tactic,
                        "wikilinks": list(wikilinks),
                        "sample_sale": [],
                        "sample_customer": [],
                    },
                )
                st["total"] += 1
                if outcome == "WON":
                    st["won"] += 1
                elif outcome == "LOST":
                    st["lost"] += 1
                if cust_text and len(st["sample_customer"]) < 2:
                    st["sample_customer"].append(cust_text[:140])
                if sale_turns and len(st["sample_sale"]) < 2:
                    st["sample_sale"].append(sale_turns[-1][:180])

        # Learn from Human-Sale takeover after AI spoke
        if ep["has_human_takeover"] and sale_turns:
            last_cust = next((t["text"] for t in reversed(ep["turns"]) if t["role"] == "customer"), "")
            takeover_tactics.append(
                {
                    "channel": ep["channel_type"],
                    "outcome": outcome,
                    "customer": last_cust[:140],
                    "sale_reply": sale_turns[-1][:220],
                }
            )

        # Detect customer questions with weak/no coverage in existing Vault
        for t in ep["turns"]:
            if t["role"] == "customer" and ("?" in t["text"] or len(t["text"]) >= 20):
                hits = search_brain(brain_root, t["text"], limit=2)
                top_score = float(hits[0]["score"]) if hits else 0.0
                if top_score < 2.0 and len(unanswered_questions) < 5:
                    unanswered_questions.append(t["text"][:160])

    hypotheses: list[dict[str, Any]] = []
    playbooks: list[dict[str, Any]] = []
    contradictions: list[dict[str, Any]] = []
    open_questions: list[dict[str, str]] = []

    for slug, st in sorted(topic_stats.items(), key=lambda kv: (-kv[1]["total"], kv[0])):
        total = st["total"]
        won = st["won"]
        lost = st["lost"]
        tactic = st["sample_sale"][0] if st["sample_sale"] else st["default_tactic"]
        conf = 3 if (won >= 1 and total >= 1) or total >= 2 else 2
        hypotheses.append(
            {
                "slug": f"suy-luan-{slug.replace('_', '-')}",
                "title": f"Mẫu hội thoại: {st['label']}",
                "evidence": f"Xuất hiện trong {total}/{len(episodes)} cuộc chat (WON={won}, LOST={lost}).",
                "confidence": conf,
                "action": tactic,
            }
        )
        playbooks.append(
            {
                "topic": st["label"],
                "customer_signal": st["sample_customer"][0] if st["sample_customer"] else st["label"],
                "winning_tactic": tactic,
                "wikilinks": st["wikilinks"],
            }
        )
        if won >= 1 and lost >= 1:
            contradictions.append(
                {
                    "existing_topic": st["label"],
                    "new_evidence": f"Cùng chủ đề '{st['label']}' có cả đơn WON ({won}) và LOST ({lost}).",
                    "suggestion": "So sánh tốc độ phản hồi và lời chốt giữa ca WON và ca LOST để chuẩn hóa kịch bản.",
                }
            )

    if takeover_tactics:
        best = takeover_tactics[0]
        hypotheses.append(
            {
                "slug": f"human-takeover-lesson-{_today()}",
                "title": f"Bài học Sale thật tiếp quản AI ({best['channel']})",
                "evidence": f"Phát hiện {len(takeover_tactics)} ca Sale thật vào xử lý sau AI (trạng thái {best['outcome']}).",
                "confidence": 3,
                "action": f"Áp dụng cách Sale thật phản hồi: \"{best['sale_reply']}\"",
            }
        )
        playbooks.append(
            {
                "topic": "Sale thật tiếp quản sau AI",
                "customer_signal": best["customer"] or "Khách cần tư vấn sâu hơn từ người thật",
                "winning_tactic": best["sale_reply"],
                "wikilinks": ["Tinh-hoa-Sale-Thuc-chien", "Chinh-sach-Bao-hanh-CitiLap"],
            }
        )

    for q_txt in unanswered_questions[:3]:
        open_questions.append(
            {
                "question": q_txt,
                "reason": "Câu hỏi khách hàng lặp lại nhưng chưa có ghi chú khớp mạnh trong Second Brain Vault.",
            }
        )

    summary = (
        f"Đã đọc {len(episodes)} cuộc hội thoại (WON={won_count}, LOST={lost_count}, "
        f"Sale tiếp quản={len(takeover_tactics)}), rút ra {len(hypotheses)} giả thuyết, "
        f"{len(playbooks)} playbook, {len(contradictions)} điểm cần đối chiếu và {len(open_questions)} câu hỏi mở."
    )
    return {
        "summary": summary,
        "hypotheses": hypotheses,
        "playbooks": playbooks,
        "contradictions": contradictions,
        "open_questions": open_questions,
        "skill_proposals": [],
    }


def reason_over_chat_episodes(brain_root: Path, episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Run 9Router reasoning when online, falling back cleanly to deterministic analysis."""
    if not episodes:
        return {
            "summary": "Không có hội thoại mới cần suy luận.",
            "hypotheses": [],
            "playbooks": [],
            "contradictions": [],
            "open_questions": [],
            "skill_proposals": [],
        }
    online = _reason_via_9router(brain_root, episodes)
    if online is not None:
        return {
            "summary": str(online.get("summary") or "Đã tổng hợp suy luận từ hội thoại qua 9Router."),
            "hypotheses": [h for h in (online.get("hypotheses") or []) if isinstance(h, dict)],
            "playbooks": [p for p in (online.get("playbooks") or []) if isinstance(p, dict)],
            "contradictions": [c for c in (online.get("contradictions") or []) if isinstance(c, dict)],
            "open_questions": [q for q in (online.get("open_questions") or []) if isinstance(q, dict)],
            "skill_proposals": [s for s in (online.get("skill_proposals") or []) if isinstance(s, dict)],
        }
    return _reason_deterministically(brain_root, episodes)


# ==================== Stage 3: Atomic Vault Promotion + Episode Persistence ====================


def _sanitize_reasoning_output(raw_bundle: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Reject any generated text with prompt injections or secrets, and scrub PII/prices."""
    blocked: list[str] = []

    def _clean_item_text(val: Any) -> str:
        s = str(val or "").strip()
        if not s:
            return ""
        if secret_hits(s):
            blocked.append("secret_detected")
            return ""
        if injection_in_output(s):
            blocked.append("injection_detected")
            return ""
        return scrub_for_second_brain(s)

    clean_hyps: list[dict[str, Any]] = []
    for h in raw_bundle.get("hypotheses") or []:
        title = _clean_item_text(h.get("title"))
        ev = _clean_item_text(h.get("evidence"))
        act = _clean_item_text(h.get("action"))
        if title and (ev or act):
            clean_hyps.append(
                {
                    "slug": slugify(str(h.get("slug") or title)),
                    "title": title[:120],
                    "evidence": ev[:400],
                    "confidence": max(1, min(3, int(h.get("confidence") or 2))),
                    "action": act[:400],
                }
            )

    clean_pbs: list[dict[str, Any]] = []
    for p in raw_bundle.get("playbooks") or []:
        topic = _clean_item_text(p.get("topic"))
        sig = _clean_item_text(p.get("customer_signal"))
        tac = _clean_item_text(p.get("winning_tactic"))
        links = [str(w).strip() for w in (p.get("wikilinks") or []) if str(w).strip()][:5]
        if topic and tac:
            clean_pbs.append(
                {
                    "topic": topic[:100],
                    "customer_signal": sig[:240],
                    "winning_tactic": tac[:400],
                    "wikilinks": links,
                }
            )

    clean_contras: list[dict[str, Any]] = []
    for c in raw_bundle.get("contradictions") or []:
        et = _clean_item_text(c.get("existing_topic"))
        ne = _clean_item_text(c.get("new_evidence"))
        sg = _clean_item_text(c.get("suggestion"))
        if et and ne:
            clean_contras.append({"existing_topic": et[:100], "new_evidence": ne[:300], "suggestion": sg[:240]})

    clean_qs: list[dict[str, str]] = []
    for q in raw_bundle.get("open_questions") or []:
        qt = _clean_item_text(q.get("question"))
        rs = _clean_item_text(q.get("reason"))
        if qt:
            clean_qs.append({"question": qt[:220], "reason": rs[:220]})

    summary = _clean_item_text(raw_bundle.get("summary")) or "Đã hoàn tất chu kỳ suy luận hội thoại."
    return {
        "summary": summary[:500],
        "hypotheses": clean_hyps,
        "playbooks": clean_pbs,
        "contradictions": clean_contras,
        "open_questions": clean_qs,
    }, blocked


def _write_reasoning_to_vault(
    brain_root: Path,
    *,
    clean: dict[str, Any],
    episodes: list[dict[str, Any]],
    reason: str,
    episode_id: str,
) -> tuple[list[str], str | None]:
    """Write distilled reasoning notes into the Vault under BrainLock and commit atomically."""
    if not is_git_checkout(brain_root):
        ensure_git_repo(brain_root)

    written: list[str] = []
    commit_hash: str | None = None

    with BrainLock(brain_root, timeout=15.0) as lk:
        if not lk.acquired:
            raise RuntimeError("Không giành được BrainLock để ghi kết quả suy luận.")

        today = _today()
        # 1. Timestamped Synthesis Wiki Note (`wiki/Suy-luan-Tu-dong-YYYY-MM-DD.md`)
        synth_title = f"Suy-luan-Tu-dong-{today}"
        synth_rel = f"wiki/{synth_title}.md"
        synth_path = brain_root / synth_rel
        lines: list[str] = []
        if synth_path.is_file():
            lines.append(synth_path.read_text(encoding="utf-8", errors="replace").rstrip())
            lines.append("")
        else:
            fm = render_frontmatter({"title": synth_title, "tags": ["brain-reasoning", "auto-learn"], "updated": today})
            lines.append(f"{fm}# Suy luận Tự động từ Hội thoại ({today})\n")

        lines.append(f"## Chu kỳ `{episode_id}` ({_now_iso()} · lý do: {reason})")
        lines.append(f"- **Tóm tắt:** {clean['summary']}")
        lines.append(f"- **Số cuộc chat đọc:** {len(episodes)}")
        if clean["hypotheses"]:
            lines.append("\n### Giả thuyết rút ra")
            for h in clean["hypotheses"]:
                lines.append(f"- **{h['title']}** (độ tin cậy {h['confidence']}/3): {h['evidence']} → *Hành động:* {h['action']}")
        if clean["playbooks"]:
            lines.append("\n### Chiến thuật thực chiến & Wikilinks")
            for p in clean["playbooks"]:
                wlinks = " ".join(f"[[{w}]]" for w in p["wikilinks"])
                lines.append(f"- **{p['topic']}**: {p['winning_tactic']} {wlinks}".strip())
        if clean["contradictions"]:
            lines.append("\n### Điểm cần đối chiếu (Mâu thuẫn)")
            for c in clean["contradictions"]:
                lines.append(f"- **{c['existing_topic']}**: {c['new_evidence']} ({c['suggestion']})")
        lines.append("")
        atomic_write_text(synth_path, "\n".join(lines))
        written.append(synth_rel)
        _merge_wiki_index_and_log(brain_root, synth_title, clean["summary"][:95], written)

        # 2. Living Objection & Closing Playbook (`wiki/Ban-do-Phan-doi-Khach-hang.md`)
        if clean["playbooks"]:
            pb_path = brain_root / OBJECTION_PLAYBOOK_REL_PATH
            existing_pb = (
                pb_path.read_text(encoding="utf-8", errors="replace")
                if pb_path.is_file()
                else (
                    render_frontmatter({"title": "Bản đồ Phản đối & Kịch bản Chốt đơn Khách hàng", "tags": ["playbook", "citilap"]})
                    + "# Bản đồ Phản đối & Kịch bản Chốt đơn Khách hàng\n\n"
                    + "Tài liệu sống tự động cập nhật từ hội thoại thật của CitiLap (đã che PII & giá cũ).\n\n"
                )
            )
            additions: list[str] = []
            for p in clean["playbooks"]:
                marker = f"### {p['topic']}"
                if marker not in existing_pb:
                    wlinks = " ".join(f"[[{w}]]" for w in p["wikilinks"])
                    additions.append(
                        f"{marker}\n- **Tín hiệu khách:** {p['customer_signal']}\n"
                        f"- **Cách xử lý chuẩn:** {p['winning_tactic']}\n"
                        + (f"- **Liên kết:** {wlinks}\n" if wlinks else "")
                    )
            if additions:
                atomic_write_text(pb_path, existing_pb.rstrip() + "\n\n" + "\n".join(additions))
                written.append(OBJECTION_PLAYBOOK_REL_PATH)
                _merge_wiki_index_and_log(brain_root, "Ban-do-Phan-doi-Khach-hang", "Bản đồ phản đối & cách chốt đơn từ chat thật", written)

        # 3. High-confidence hypotheses -> `memory/facts/<slug>.md` + `memory/MEMORY.md`
        for h in clean["hypotheses"]:
            if int(h.get("confidence") or 0) < 2:
                continue
            fact_rel = f"memory/facts/{h['slug']}.md"
            fact_path = brain_root / fact_rel
            fact_fm = render_frontmatter(
                {
                    "title": h["title"],
                    "kind": "reasoning",
                    "confidence": h["confidence"],
                    "updated": today,
                    "episode": episode_id,
                }
            )
            fact_body = (
                f"{fact_fm}# {h['title']}\n\n"
                f"- **Bằng chứng hội thoại:** {h['evidence']}\n"
                f"- **Đề xuất hành động:** {h['action']}\n"
                f"- **Nguồn tổng hợp:** [[{synth_title}]]\n"
            )
            atomic_write_text(fact_path, fact_body)
            written.append(fact_rel)
            _merge_memory_index(brain_root, h["slug"], h["title"], h["action"][:90], written)

        # 4. Contradictions & Open Questions -> `wiki/_open-questions.md`
        for c in clean["contradictions"]:
            _append_open_question(brain_root, c["existing_topic"], f"{c['new_evidence']} — {c['suggestion']}", written)
        for q in clean["open_questions"]:
            _append_open_question(brain_root, q["question"][:80], q["reason"], written)

        # 5. Append reasoning log (`memory/_reasoning_log.md`)
        log_path = brain_root / REASONING_LOG_REL_PATH
        cur_rlog = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else "# Nhật ký Tự Suy Luận\n\n"
        atomic_write_text(
            log_path,
            cur_rlog.rstrip() + f"\n- [{_now_iso()}] `{episode_id}` ({reason}): {clean['summary']}\n",
        )
        written.append(REASONING_LOG_REL_PATH)

        # 6. Update incremental cursors in `memory/_reasoning_state.json`
        state = get_reasoning_state(brain_root)
        cursors: dict[str, str] = state.get("conv_cursors") or {}
        total_msgs = 0
        for ep in episodes:
            cursors[ep["conversation_id"]] = ep["last_message_id"]
            total_msgs += int(ep.get("message_count") or 0)
        state["conv_cursors"] = cursors
        state["total_episodes"] = int(state.get("total_episodes") or 0) + 1
        state["total_conversations_read"] = int(state.get("total_conversations_read") or 0) + len(episodes)
        state["total_messages_read"] = int(state.get("total_messages_read") or 0) + total_msgs
        state["last_run_at"] = _now_iso()
        state["last_episode_id"] = episode_id
        _save_reasoning_state(brain_root, state)
        written.append(STATE_REL_PATH)

        dedup_written = list(dict.fromkeys(written))
        commit_hash = commit_paths(
            brain_root,
            dedup_written,
            f"learn: brain-reason ({reason}) — {len(episodes)} chats",
        )

    invalidate_vault_cache(brain_root)
    invalidate_graph_cache(brain_root)
    return dedup_written, commit_hash


def run_chat_reasoning_cycle(
    db: Session,
    brain_root: Path,
    *,
    limit_conversations: int = 20,
    rescan_all: bool = False,
    mode: str | None = None,
    reason: str = "manual",
) -> dict[str, Any]:
    """
    Execute one full incremental Chat-Reading & Self-Reasoning cycle on `brain_root`:
    1. Read unread/updated chats safely (scrubbing PII, prices, secrets & injections).
    2. Synthesize hypotheses, playbooks, contradictions, and open questions.
    3. If mode == 'auto', atomically write Vault artifacts + Git commit + update cursor.
    4. Persist `BrainReasoningEpisode` row in DB.
    """
    cfg = get_learn_config(brain_root)
    raw_mode = (mode or str(cfg.get("mode") or "auto")).strip().lower()
    if raw_mode == "propose":
        raw_mode = "suggest"
    effective_mode = raw_mode if raw_mode in ("auto", "suggest", "dry-run", "off") else "auto"

    episode_id = f"bre_{uuid.uuid4().hex[:12]}"
    episodes = collect_unread_chat_episodes(
        db,
        brain_root,
        limit_conversations=limit_conversations,
        rescan_all=rescan_all,
    )
    total_messages = sum(int(ep.get("message_count") or 0) for ep in episodes)

    if not episodes:
        if _has_episode_table(db):
            db.add(
                BrainReasoningEpisode(
                    id=episode_id,
                    brain_name=brain_root.name,
                    trigger_reason=reason,
                    mode=effective_mode,
                    conversations_scanned=0,
                    messages_read=0,
                    hypotheses_count=0,
                    summary_text="Chưa có đoạn chat mới (hoặc đã đọc hết ở chu kỳ trước).",
                    status="NO_NEW_DATA",
                    created_at=utcnow(),
                )
            )
            db.commit()
        return {
            "ok": True,
            "episode_id": episode_id,
            "brain": brain_root.name,
            "status": "NO_NEW_DATA",
            "mode": effective_mode,
            "conversations_scanned": 0,
            "messages_read": 0,
            "hypotheses": [],
            "playbooks": [],
            "contradictions": [],
            "open_questions": [],
            "written_paths": [],
            "commit": None,
            "summary": "Chưa có đoạn chat mới (hoặc đã đọc hết ở chu kỳ trước).",
        }

    raw_bundle = reason_over_chat_episodes(brain_root, episodes)
    clean, blocked = _sanitize_reasoning_output(raw_bundle)

    written_paths: list[str] = []
    commit_hash: str | None = None
    status = "PROPOSED"

    if effective_mode == "auto":
        if not clean["hypotheses"] and not clean["playbooks"] and not clean["open_questions"] and blocked:
            status = "BLOCKED"
        else:
            written_paths, commit_hash = _write_reasoning_to_vault(
                brain_root,
                clean=clean,
                episodes=episodes,
                reason=reason,
                episode_id=episode_id,
            )
            status = "COMPLETED"
            _append_learn_log(
                brain_root,
                kind="reason",
                status=f"auto ({reason})",
                summary=clean["summary"],
                details=[
                    f"Episode {episode_id}: {len(episodes)} chats, {total_messages} tin nhắn",
                    f"Ghi {len(written_paths)} file, commit={commit_hash or 'none'}",
                ],
            )
    else:
        _append_learn_log(
            brain_root,
            kind="reason",
            status=f"{effective_mode} ({reason})",
            summary=clean["summary"],
            details=[f"Chỉ đề xuất ({effective_mode}), chưa ghi Vault ({len(episodes)} chats)."],
        )

    if _has_episode_table(db):
        db.add(
            BrainReasoningEpisode(
                id=episode_id,
                brain_name=brain_root.name,
                trigger_reason=reason,
                mode=effective_mode,
                conversations_scanned=len(episodes),
                messages_read=total_messages,
                hypotheses_count=len(clean["hypotheses"]),
                hypotheses_json=json.dumps(clean["hypotheses"], ensure_ascii=False),
                playbooks_json=json.dumps(clean["playbooks"], ensure_ascii=False),
                contradictions_json=json.dumps(clean["contradictions"], ensure_ascii=False),
                open_questions_json=json.dumps(clean["open_questions"], ensure_ascii=False),
                vault_paths_written_json=json.dumps(written_paths, ensure_ascii=False),
                summary_text=clean["summary"],
                git_commit_hash=commit_hash,
                status=status,
                created_at=utcnow(),
            )
        )
        db.commit()

    return {
        "ok": status != "BLOCKED",
        "episode_id": episode_id,
        "brain": brain_root.name,
        "status": status,
        "mode": effective_mode,
        "conversations_scanned": len(episodes),
        "messages_read": total_messages,
        "hypotheses": clean["hypotheses"],
        "playbooks": clean["playbooks"],
        "contradictions": clean["contradictions"],
        "open_questions": clean["open_questions"],
        "written_paths": written_paths,
        "commit": commit_hash,
        "blocked": blocked,
        "summary": clean["summary"],
    }


def list_reasoning_episodes(
    db: Session,
    *,
    brain_name: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Return recent `BrainReasoningEpisode` records (safe if table not yet created)."""
    if not _has_episode_table(db):
        return []
    q = db.query(BrainReasoningEpisode)
    if brain_name:
        q = q.filter(BrainReasoningEpisode.brain_name == brain_name)
    rows = q.order_by(BrainReasoningEpisode.created_at.desc()).limit(max(1, min(100, int(limit)))).all()
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            hyps = json.loads(r.hypotheses_json or "[]")
        except Exception:
            hyps = []
        try:
            pbs = json.loads(r.playbooks_json or "[]")
        except Exception:
            pbs = []
        try:
            contras = json.loads(r.contradictions_json or "[]")
        except Exception:
            contras = []
        try:
            oqs = json.loads(r.open_questions_json or "[]")
        except Exception:
            oqs = []
        try:
            paths = json.loads(r.vault_paths_written_json or "[]")
        except Exception:
            paths = []
        out.append(
            {
                "id": r.id,
                "brain_name": r.brain_name,
                "trigger_reason": r.trigger_reason,
                "mode": r.mode,
                "conversations_scanned": r.conversations_scanned,
                "messages_read": r.messages_read,
                "hypotheses_count": r.hypotheses_count,
                "hypotheses": hyps,
                "playbooks": pbs,
                "contradictions": contras,
                "open_questions": oqs,
                "vault_paths_written": paths,
                "summary_text": r.summary_text,
                "git_commit_hash": r.git_commit_hash,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
        )
    return out


# ==================== Stage 4: Grounded Q&A over Brain + Reasoning + KB ====================


def ask_brain_with_reasoning(
    db: Session,
    brain_root: Path,
    *,
    question: str,
) -> dict[str, Any]:
    """
    Answer a question grounded in Vault (`search_brain`, `MEMORY.md`), recent
    `BrainReasoningEpisode` insights, and `KBExample`s, citing `[[wikilink]]` sources.
    Never invents laptop prices (explicitly directs to live CatalogAdapter).
    """
    clean_q = sanitize_source(scrub_for_second_brain((question or "").strip()))
    if not clean_q:
        return {"ok": False, "error": "Vui lòng nhập câu hỏi cho Bộ não AI."}

    vault_hits = search_brain(brain_root, clean_q, limit=5)
    mem_idx = read_memory_index(brain_root, max_chars=2500)
    recent_eps = list_reasoning_episodes(db, brain_name=brain_root.name, limit=4)

    kb_hits: list[dict[str, Any]] = []
    try:
        from app.autosale.semantic_memory import retrieve_similar_kb_examples

        kb_hits = retrieve_similar_kb_examples(db, query_text=clean_q, top_k=3)
    except Exception:
        kb_hits = []

    citations: list[str] = []
    for h in vault_hits:
        rel = str(h.get("rel_path") or "")
        title = str(h.get("title") or rel)
        if rel:
            stem = Path(rel).stem
            citations.append(f"[[{stem}]] ({rel})" if stem != title else f"[[{stem}]]")

    answer = ""
    source_mode = "offline_synthesis"
    if settings.ai_provider_mode in ("direct_9router", "cloud_ai") and (
        settings.ai_provider_mode == "cloud_ai" or settings.ninerouter_api_key.strip()
    ):
        try:
            ctx_blob = {
                "memory_index": mem_idx[:1800],
                "vault_hits": [{"title": h["title"], "path": h["rel_path"], "snippet": h["snippet"]} for h in vault_hits],
                "recent_reasoning": [{"summary": e["summary_text"], "hypotheses": e["hypotheses"][:3]} for e in recent_eps],
                "kb_examples": [{"q": k.get("customer_question"), "a": k.get("sale_answer")} for k in kb_hits],
            }
            ask_msgs = [
                {
                    "role": "system",
                    "content": (
                        "Bạn là Bộ não Tự Suy Luận CitiLap. Trả lời câu hỏi dựa trên bằng chứng "
                        "trong Vault, Suy luận gần đây và KB thực chiến. Trích dẫn nguồn dạng [[tên_file]]. "
                        "KHÔNG tự bịa giá laptop — nhắc kiểm tra Catalog tồn kho hiện tại nếu liên quan giá."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Câu hỏi: {clean_q}\n\nNgữ cảnh:\n{json.dumps(ctx_blob, ensure_ascii=False)}",
                },
            ]
            raw_ans = ""
            if settings.ai_provider_mode == "cloud_ai":
                from app.ai.providers import call_cloud_chat_completion

                ok_c, data_c, meta_c = call_cloud_chat_completion(ask_msgs, role="select", temperature=0.2)
                if ok_c and isinstance(data_c, dict):
                    raw_ans = str(data_c["choices"][0]["message"]["content"] or "").strip()
                    source_mode = str(meta_c.get("provider") or "cloud_ai")
            else:
                url = f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions"
                with httpx.Client(timeout=min(20.0, float(settings.ai_timeout_seconds))) as client:
                    resp = client.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {settings.ninerouter_api_key.strip()}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": settings.ninerouter_select_model or settings.ninerouter_classify_model,
                            "messages": ask_msgs,
                            "temperature": 0.2,
                        },
                    )
                if resp.status_code == 200:
                    raw_ans = str(resp.json()["choices"][0]["message"]["content"] or "").strip()
                    source_mode = "9router"
            if raw_ans and not injection_in_output(raw_ans) and not secret_hits(raw_ans):
                answer = scrub_for_second_brain(raw_ans)
        except Exception:
            answer = ""

    if not answer:
        parts: list[str] = [f"Tổng hợp suy luận từ Bộ não `{brain_root.name}` cho câu hỏi: \"{clean_q}\""]
        if vault_hits:
            parts.append("• Tri thức Vault khớp nhất:")
            for h in vault_hits[:3]:
                parts.append(f"  - [[{Path(h['rel_path']).stem}]] ({h['title']}): {str(h.get('snippet') or '')[:180]}")
        else:
            parts.append("• Chưa thấy ghi chú trùng khớp trực tiếp trong Vault — cần bổ sung tài liệu hoặc chạy đọc chat.")

        if recent_eps:
            latest_ep = next((e for e in recent_eps if e.get("status") == "COMPLETED"), recent_eps[0])
            parts.append(f"• Suy luận gần nhất ({latest_ep.get('status')}): {latest_ep.get('summary_text')}")
            for hyp in (latest_ep.get("hypotheses") or [])[:2]:
                parts.append(f"  - Giả thuyết: {hyp.get('title')} → {hyp.get('action')}")

        if kb_hits:
            parts.append("• Mẫu thực chiến từ Semantic KB:")
            for k in kb_hits[:2]:
                parts.append(f"  - Khách hỏi: \"{str(k.get('customer_question') or '')[:90]}\" → Sale đáp: \"{str(k.get('sale_answer') or '')[:120]}\"")

        parts.append("• Lưu ý Truth Guardrail: Giá & cấu hình máy thực tế luôn tra cứu trực tiếp từ CatalogAdapter (CON_HANG).")
        answer = "\n".join(parts)

    return {
        "ok": True,
        "brain": brain_root.name,
        "question": clean_q,
        "answer": answer,
        "mode": source_mode,
        "citations": citations,
        "vault_hits_count": len(vault_hits),
        "kb_hits_count": len(kb_hits),
        "episodes_used": len(recent_eps),
    }
