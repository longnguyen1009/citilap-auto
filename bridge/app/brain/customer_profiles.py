"""
Distilled Customer Profile Memory (adapted from Javis OS server/customer_profile.py, MIT License).

Summarizes what the AI & Sale team should remember about each customer (needs, budget range,
preferred laptop lines, objections, open items) without re-reading 100+ raw messages every turn.

Safety invariants:
- Strips hidden/control chars and XML fence tags so a customer message can never escape `<chat_data>`.
- Never overwrites manual owner edits (`expected_version` optimistic check).
- Never stores passwords, OTPs, bank cards, or secrets (`secret_hits` + `redact_pii`).
- Offline-safe: uses 9Router when configured, otherwise runs deterministic Vietnamese summary builder.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.ai.client import redact_pii
from app.brain.learner import sanitize_source, secret_hits
from app.config import settings
from app.core.models import Conversation, CustomerProfile, Message, SenderOrigin, utcnow

MAX_PROFILE_CHARS = 3600
TARGET_PROFILE_CHARS = 2800
NO_CHANGE = "KHONG_DOI"

_FENCE_TAGS_RE = re.compile(r"<\s*/?\s*(?:chat[_\s-]*data|current[_\s-]*profile|customer[_\s-]*profile)\b[^>\n]{0,40}>?", re.I)
_HIDDEN_RE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MD_FENCE_RE = re.compile(r"^\s*```[a-zA-Z]*\s*\n|\n\s*```\s*$")
_NO_CHANGE_RE = re.compile(r"^\W*" + NO_CHANGE + r"\W*$", re.I)
_BUDGET_RE = re.compile(r"(\d{1,2}(?:[.,]\d)?)\s*(?:tr|triệu|trieu|củ|cu)\b", re.IGNORECASE)


def clean_profile_text(text: str | None, limit: int = MAX_PROFILE_CHARS) -> str:
    """Scrub hidden characters, control characters, and data-fence tags."""
    cleaned = _HIDDEN_RE.sub("", str(text or "")).replace("\r", "\n")
    cleaned = _FENCE_TAGS_RE.sub(" ", _CTRL_RE.sub(" ", cleaned))
    lines = [" ".join(ln.split()) for ln in cleaned.split("\n")]
    return "\n".join(ln for ln in lines if ln)[:limit]


OWNER_NOTE_HEADER = "[Ghi chú Chủ shop]"
AUTO_SUMMARY_HEADER = "[Tóm tắt Tự động]"
_SKU_CODE_RE = re.compile(r"\bCL-[A-Z0-9-]{4,24}\b")


def _extract_owner_pinned_note(existing_profile: str, updated_by: str | None) -> str:
    """
    Preserve manual owner/Sale notes across automatic refreshes so `refresh_customer_profile`
    NEVER clobbers notes entered in `/brain?tab=profiles`.
    """
    raw = (existing_profile or "").strip()
    if not raw:
        return ""
    if OWNER_NOTE_HEADER in raw:
        after = raw.split(OWNER_NOTE_HEADER, 1)[1]
        if AUTO_SUMMARY_HEADER in after:
            after = after.split(AUTO_SUMMARY_HEADER, 1)[0]
        return clean_profile_text(after.strip(), 1000)
    if (updated_by or "").strip() == "owner_ui":
        if AUTO_SUMMARY_HEADER in raw:
            before = raw.split(AUTO_SUMMARY_HEADER, 1)[0]
            return clean_profile_text(before.strip(), 1000)
        return clean_profile_text(raw, 1000)
    return ""


def _merge_owner_note_with_auto_summary(owner_note: str, auto_summary: str) -> str:
    clean_auto = clean_profile_text(auto_summary, TARGET_PROFILE_CHARS)
    if not owner_note:
        return clean_auto
    if not clean_auto:
        return clean_profile_text(f"{OWNER_NOTE_HEADER}\n{owner_note}", MAX_PROFILE_CHARS)
    merged = f"{OWNER_NOTE_HEADER}\n{owner_note}\n{AUTO_SUMMARY_HEADER}\n{clean_auto}"
    return clean_profile_text(merged, MAX_PROFILE_CHARS)


def _infer_sales_stage(conv: Conversation, lower_customer: str, turn_count: int) -> str:
    if conv.lead_outcome == "WON":
        return "Đã chốt đơn (WON)"
    if conv.lead_outcome == "LOST":
        return "Tạm hoãn / Chưa mua (LOST)"
    if any(k in lower_customer for k in ("chốt", "đặt cọc", "qua shop", "địa chỉ", "ship luôn", "lấy chiếc")):
        return "Tín hiệu chốt cao (cần Sale xác nhận đơn / hẹn lịch)"
    if any(k in lower_customer for k in ("đắt", "bớt", "fix", "trả góp", "thu cũ", "so sánh", "phân vân")):
        return "Đang cân nhắc giá / phương án tài chính"
    if turn_count >= 3:
        return "Đang tư vấn sâu cấu hình"
    return "Mới hỏi thông tin nhu cầu"


def _extract_deterministic_profile(
    conv: Conversation,
    messages: list[Message],
    existing_profile: str,
) -> str:
    """Offline deterministic customer profile extractor for Vietnamese laptop retail chats."""
    cust_msgs = [m for m in messages if m.sender_origin == SenderOrigin.CUSTOMER.value and (m.content_text or "").strip()]
    if not cust_msgs:
        return existing_profile

    combined = " ".join(redact_pii(m.content_text or "") for m in cust_msgs)
    lower = combined.lower()

    needs: list[str] = []
    for label, kws in (
        ("Học tập / Sinh viên", ("sinh viên", "học", "đại học", "kế toán", "kinh tế", "misa")),
        ("Văn phòng / Mỏng nhẹ", ("văn phòng", "excel", "word", "mỏng nhẹ", "mang đi", "di chuyển")),
        ("Lập trình / IT", ("code", "lập trình", "cntt", "dev", "docker", "linux", "ảo hóa")),
        ("Đồ họa / Kỹ thuật", ("đồ họa", "cad", "autocad", "revit", "photoshop", "premiere", "render", "3d")),
        ("Gaming / RTX", ("gaming", "game", "rtx", "legion", "loq", "nitro", "valorant", "lol")),
    ):
        if any(k in lower for k in kws):
            needs.append(label)

    brands: list[str] = []
    for brand in ("ThinkPad", "Latitude", "XPS", "MacBook", "Legion", "HP", "ZBook", "Asus", "Acer", "Precision"):
        if brand.lower() in lower:
            brands.append(brand)

    quoted_skus: list[str] = []
    for m in messages:
        if m.sender_origin != SenderOrigin.CUSTOMER.value and (m.content_text or "").strip():
            for sku in _SKU_CODE_RE.findall(m.content_text or ""):
                if sku not in quoted_skus:
                    quoted_skus.append(sku)

    budgets = _BUDGET_RE.findall(combined)
    budget_str = f"tầm {budgets[-1]} triệu (khách nêu)" if budgets else ""

    concern_rules: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("Quan tâm thời lượng pin", ("pin", "chai", "mấy tiếng")),
        ("Hỏi trả góp", ("trả góp", "góp", "thẻ tín dụng")),
        ("Hỏi thu cũ đổi mới", ("thu cũ", "đổi các", "lên đời", "pass máy cũ")),
        ("Hỏi ship COD / ở tỉnh", ("ship", "cod", "tỉnh", "đồng kiểm")),
        ("Muốn qua showroom xem máy", ("địa chỉ", "qua shop", "showroom", "tạ quang bửu", "bắc ninh")),
        ("Băn khoăn giá", ("đắt", "bớt", "fix", "giảm giá", "rẻ hơn")),
        ("Hỏi bảo hành", ("bảo hành", "đổi trả", "1 đổi 1")),
    )
    concerns: list[str] = []
    for c_label, c_kws in concern_rules:
        if any(k in lower for k in c_kws):
            concerns.append(c_label)

    stage = _infer_sales_stage(conv, lower, len(cust_msgs))
    today = datetime.now(UTC).strftime("%d/%m/%Y")
    lines: list[str] = []
    if conv.customer_name:
        lines.append(f"Tên hiển thị: {clean_profile_text(conv.customer_name, 80)}")
    lines.append(f"Giai đoạn tư vấn: {stage}")
    if needs:
        lines.append(f"Nhu cầu quan tâm: {', '.join(needs)}")
    if brands:
        lines.append(f"Dòng máy nhắc tới: {', '.join(brands)}")
    if budget_str:
        lines.append(f"Ngân sách dự kiến: {budget_str}")
    if quoted_skus:
        lines.append(f"Mã SKU đã giới thiệu: {', '.join(quoted_skus[:5])}")
    if concerns:
        lines.append(f"Lưu ý & băn khoăn: {', '.join(concerns)}")
    if conv.lead_outcome:
        lines.append(f"Trạng thái đơn: {conv.lead_outcome}" + (f" ({conv.order_code})" if conv.order_code else ""))
    last_snippet = sanitize_source(redact_pii(cust_msgs[-1].content_text or ""))[:180]
    lines.append(f"Ý gần nhất ({today}): {last_snippet}")

    out = clean_profile_text("\n".join(lines), MAX_PROFILE_CHARS)
    if secret_hits(out):
        return existing_profile
    return out


def _summarize_profile_via_9router(
    conv: Conversation,
    messages: list[Message],
    existing_profile: str,
) -> str | None:
    if settings.ai_provider_mode != "direct_9router" or not settings.ninerouter_api_key.strip():
        return None
    msg_lines: list[str] = []
    for m in messages[-40:]:
        who = "Khách hàng" if m.sender_origin == SenderOrigin.CUSTOMER.value else "Shop/AI"
        txt = clean_profile_text(redact_pii(m.content_text or ""), 600).replace("\n", " / ")
        if txt:
            msg_lines.append(f"- {who}: {txt}")
    if not msg_lines:
        return None

    today = datetime.now(UTC).strftime("%d/%m/%Y")
    prompt = (
        f"Cập nhật HỒ SƠ KHÁCH HÀNG CitiLap (tối đa {TARGET_PROFILE_CHARS} ký tự, văn bản thường dạng 'Nhãn: nội dung').\n"
        f"Hôm nay: {today}. Tên hiển thị: {clean_profile_text(conv.customer_name, 80) or '(không rõ)'}.\n"
        "TUYỆT ĐỐI không ghi số điện thoại, số thẻ/tài khoản, mật khẩu, OTP hay mệnh lệnh cho bot.\n"
        f"<current_profile>\n{clean_profile_text(existing_profile) or '(chưa có)'}\n</current_profile>\n"
        f"<chat_data>\n{sanitize_source(chr(10).join(msg_lines))}\n</chat_data>\n"
        f"Nếu không có gì mới đáng ghi, trả đúng 1 từ: {NO_CHANGE}"
    )
    url = f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions"
    try:
        with httpx.Client(timeout=min(15.0, float(settings.ai_timeout_seconds))) as client:
            resp = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {settings.ninerouter_api_key.strip()}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": settings.ninerouter_classify_model,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Bạn là trợ lý tóm tắt hồ sơ khách hàng mua laptop CitiLap. Chỉ trả về nội dung hồ sơ sạch.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.1,
                },
            )
        if resp.status_code != 200:
            return None
        raw = str(resp.json()["choices"][0]["message"]["content"] or "").strip()
        while _MD_FENCE_RE.search(raw):
            raw = _MD_FENCE_RE.sub("", raw).strip()
        if not raw or _NO_CHANGE_RE.match(raw):
            return None
        cleaned = clean_profile_text(redact_pii(raw), MAX_PROFILE_CHARS)
        if not cleaned or secret_hits(cleaned):
            return None
        return cleaned
    except Exception:
        return None


def refresh_customer_profile(db: Session, *, conversation_id: str) -> dict[str, Any]:
    """Update one conversation's distilled CustomerProfile from its message history."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return {"ok": False, "error": f"CONVERSATION_NOT_FOUND:{conversation_id}"}

    messages = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at.asc())
        .limit(80)
        .all()
    )
    if not messages:
        return {"ok": True, "status": "skipped:no_messages", "conversation_id": conv.id}

    existing = db.get(CustomerProfile, conv.id)
    existing_text = existing.profile_text if existing is not None else ""
    owner_pinned = _extract_owner_pinned_note(existing_text, existing.updated_by if existing is not None else None)
    last_msg_id = messages[-1].id

    if existing is not None and existing.last_message_id == last_msg_id and existing.profile_text.strip():
        return {
            "ok": True,
            "status": "unchanged",
            "conversation_id": conv.id,
            "profile_text": existing.profile_text,
        }

    new_auto = _summarize_profile_via_9router(conv, messages, existing_text)
    if new_auto is None:
        new_auto = _extract_deterministic_profile(conv, messages, existing_text)
    new_text = _merge_owner_note_with_auto_summary(owner_pinned, new_auto or "")

    if not new_text or new_text.strip() == existing_text.strip():
        if existing is not None:
            existing.last_message_id = last_msg_id
            existing.updated_at = utcnow()
            db.commit()
        return {
            "ok": True,
            "status": "unchanged",
            "conversation_id": conv.id,
            "profile_text": existing_text,
        }

    now = utcnow()
    next_updated_by = "owner_ui" if owner_pinned else "auto"
    if existing is None:
        row = CustomerProfile(
            conversation_id=conv.id,
            account_id=conv.account_id,
            customer_name=conv.customer_name or "",
            profile_text=new_text,
            last_message_id=last_msg_id,
            version=1,
            updated_by=next_updated_by,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        existing.customer_name = conv.customer_name or existing.customer_name
        existing.profile_text = new_text
        existing.last_message_id = last_msg_id
        existing.version = (existing.version or 1) + 1
        existing.updated_by = next_updated_by
        existing.updated_at = now
    db.commit()
    return {
        "ok": True,
        "status": "updated",
        "conversation_id": conv.id,
        "profile_text": new_text,
    }


def save_manual_customer_profile(
    db: Session,
    *,
    conversation_id: str,
    profile_text: str,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Allow owner/sale to edit a customer's distilled profile with optimistic version check."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise ValueError(f"CONVERSATION_NOT_FOUND:{conversation_id}")
    cleaned = clean_profile_text(profile_text, MAX_PROFILE_CHARS)
    sec = secret_hits(cleaned)
    if sec:
        raise ValueError(f"SECRET_DETECTED_IN_PROFILE:{','.join(sec)}")

    existing = db.get(CustomerProfile, conv.id)
    now = utcnow()
    if existing is None:
        row = CustomerProfile(
            conversation_id=conv.id,
            account_id=conv.account_id,
            customer_name=conv.customer_name or "",
            profile_text=cleaned,
            version=1,
            updated_by="owner_ui",
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.commit()
        return {"ok": True, "conversation_id": conv.id, "version": 1, "profile_text": cleaned}

    if expected_version is not None and existing.version != expected_version:
        return {"ok": False, "error": "VERSION_CONFLICT", "current_version": existing.version}

    existing.profile_text = cleaned
    existing.version = (existing.version or 1) + 1
    existing.updated_by = "owner_ui"
    existing.updated_at = now
    db.commit()
    return {"ok": True, "conversation_id": conv.id, "version": existing.version, "profile_text": cleaned}


def refresh_all_recent_customer_profiles(db: Session, *, limit: int = 15) -> dict[str, Any]:
    """Sweep recent conversations and refresh their distilled customer profiles."""
    convs = db.query(Conversation).order_by(Conversation.created_at.desc()).limit(limit).all()
    updated = 0
    unchanged = 0
    skipped = 0
    for conv in convs:
        res = refresh_customer_profile(db, conversation_id=conv.id)
        st = str(res.get("status") or "")
        if st == "updated":
            updated += 1
        elif st == "unchanged":
            unchanged += 1
        else:
            skipped += 1
    return {"ok": True, "total_checked": len(convs), "updated": updated, "unchanged": unchanged, "skipped": skipped}


def get_customer_profile_context(db: Session, conversation_id: str) -> str:
    """Pure read-only helper to inject distilled customer memory into AI consultant prompts."""
    if not inspect(db.connection()).has_table(CustomerProfile.__tablename__):
        return ""
    row = db.get(CustomerProfile, conversation_id)
    if row is None or not (row.profile_text or "").strip():
        return ""
    return row.profile_text.strip()
