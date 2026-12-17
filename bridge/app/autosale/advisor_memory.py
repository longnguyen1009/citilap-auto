"""Conversation-scoped Sale instructions, independent of the history reset boundary."""
import hashlib
import json
from datetime import UTC

from app.brain.sales_brain import memory
from app.core.models import Conversation, ConversationInternalNote, CustomerPhoneIdentity, Message, Task, utcnow


def note_id(cid, prefix="pref_"):
    return prefix + hashlib.sha256(cid.encode()).hexdigest()[:56]


def boundary(db, cid):
    row = db.get(ConversationInternalNote, note_id(cid))
    return row if row and row.conversation_id == cid and row.author == "CitiLap Brain" else None


def instruction(db, cid):
    row = db.get(ConversationInternalNote, note_id(cid, "pref_ai_"))
    return row if row and row.conversation_id == cid and row.author == "Sale" else None


def after(ts, cutoff):
    def aware(value):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware(ts) > aware(cutoff)


def timestamp(ts):
    return (ts.astimezone(UTC) if ts.tzinfo else ts).strftime("%Y-%m-%dT%H:%M:%SZ")


def history_entries(db, cid, rows):
    """Use the same reset, privacy and delivery evidence for recent, paged and summarized history."""
    from sqlalchemy import or_

    from app.core.models import OutboundDispatch

    conv = db.get(Conversation, cid)
    if not conv:
        return []
    marker = boundary(db, cid)
    visible = [m for m in rows if m.account_id == conv.account_id and m.conversation_id == cid
               and (not marker or after(m.created_at, marker.created_at)) and (m.content_text or "").strip()]
    outgoing = [m for m in visible if m.sender_origin != "CUSTOMER"]
    states = {}
    if outgoing:
        # Human messages exist locally even before dispatch. Match the stored ID, never their text.
        sources = [m.source_id for m in outgoing if m.source_id]
        tasks = db.query(Task.id, Task.payload_json, Task.status, OutboundDispatch.source_id).outerjoin(
            OutboundDispatch, OutboundDispatch.task_id == Task.id,
        ).filter(
            Task.conversation_id == cid, Task.account_id == conv.account_id, Task.type == "MESSENGER_SEND",
            or_(Task.id.in_([src.split(":")[-1] for src in sources]), OutboundDispatch.source_id.in_(sources),
                *(Task.payload_json.contains(m.id, autoescape=True) for m in outgoing if m.sender_origin != "AI")),
        ).order_by(Task.created_at, Task.id)
        for tid, payload, status, source in tasks:
            state = "sent" if status == "SUCCEEDED" else status.lower()
            states[tid] = state
            if source:
                states[source] = state
            try:
                local_id = json.loads(payload).get("local_message_id")
            except (ValueError, AttributeError, TypeError):
                continue
            if isinstance(local_id, str):
                states[local_id] = state
    result = []
    for m in visible:
        if m.sender_origin == "CUSTOMER":
            result.append((m, "received"))
            continue
        src = m.source_id or ""
        if src.startswith(("br:grp_draft:", "br:ui:")) or m.content_text.startswith(("[NHÁP ", "[AI NHÁP ", "[AI FOLLOW-UP ")):
            continue
        state = states.get(m.id) or states.get(src) or states.get(src.split(":")[-1])
        if not state:
            state = "recorded_only" if m.external_msg_id.startswith("m_hum_ui_") else "observed"
        result.append((m, state))
    return result


def format_turn(m, status):
    from app.ai.client import redact_pii

    role = {"CUSTOMER": "KHÁCH", "AI": "TRỢ LÝ CITILAP"}.get(m.sender_origin, "SALE CITILAP")
    # Keep unconfirmed actions visible as status only. Their draft text is not customer history.
    text = m.content_text.strip() if status in ("received", "sent", "observed") else ""
    return f"[{m.id} {timestamp(m.created_at)} {status}] {role}: {redact_pii(text)}"


def recall(db, cid):
    conv = db.get(Conversation, cid)
    if not conv:
        return {}
    marker = boundary(db, cid)
    query = db.query(Message.content_text).filter_by(
        conversation_id=cid, account_id=conv.account_id, sender_origin="CUSTOMER",
    )
    seed = {}
    if marker:
        seed = json.loads(marker.note_text)
        query = query.filter(Message.created_at > marker.created_at)
    ordered = query.order_by(Message.created_at, Message.id).yield_per(128)
    return memory((row[0] or "" for row in ordered), seed)


def peers(db, cid):
    phones = db.query(CustomerPhoneIdentity.phone_norm).filter(
        CustomerPhoneIdentity.conversation_id == cid, CustomerPhoneIdentity.phone_norm != "")
    return (db.query(Conversation).join(CustomerPhoneIdentity, CustomerPhoneIdentity.conversation_id == Conversation.id)
            .filter(CustomerPhoneIdentity.phone_norm.in_(phones), Conversation.id != cid)
            .distinct().order_by(Conversation.created_at.desc()).limit(15).all())


def invalidate_context(db, cid, version):
    """Claim one version and invalidate unsent AI work in the caller's transaction."""
    from app.autosale.inbox_pro import clear_conversation_ai_draft
    from app.autosale.smart_delay import cancel_inbound_message_batch

    # Conditional write also serializes editors on SQLite, where FOR UPDATE is ignored.
    claimed = db.query(Conversation).filter(
        Conversation.id == cid, Conversation.context_version == version,
    ).update({Conversation.context_version: Conversation.context_version + 1}, synchronize_session="fetch")
    if claimed != 1:
        raise ValueError("Hội thoại đã thay đổi. Hãy tải lại trước khi sửa.")
    cancel_inbound_message_batch(db, conversation_id=cid)
    db.query(Task).filter(
        Task.conversation_id == cid, Task.type == "MESSENGER_SEND", Task.origin == "AI",
        Task.status.in_(("PENDING", "LEASED")),
    ).update({"status": "CANCELLED_STALE", "error_message": "MEMORY_CHANGED"}, synchronize_session="fetch")
    clear_conversation_ai_draft(db, cid, commit=False)


def replace(db, cid, version, action, correction="", source="", confirmed=False):
    from app.autosale.followups import cancel_followups_for_conversation
    from app.autosale.inbox_pro import customer_opted_out
    from app.config import settings
    from app.laptop_advisor import preference_snapshot

    invalidate_context(db, cid, version)
    live = settings.ai_provider_mode in ("direct_9router", "cloud_ai")
    if live and action in ("edit", "clear"):
        from app.ai.client import redact_pii
        from app.brain.customer_profiles import clean_profile_text
        from app.brain.learner import secret_hits

        row = instruction(db, cid)
        if action == "clear":
            if row:
                db.delete(row)
        else:
            note = clean_profile_text(redact_pii(correction), 240)
            if not note or len(correction) > 240 or secret_hits(note):
                raise ValueError("Nhập chỉ dẫn tối đa 240 ký tự, không chứa dữ liệu nhạy cảm.")
            if not row:
                row = ConversationInternalNote(id=note_id(cid, "pref_ai_"), conversation_id=cid, author="Sale")
                db.add(row)
            row.created_at = utcnow()
            row.note_text = note
        db.commit()
        return
    current = {"opt_out": customer_opted_out(db, cid)} if live else recall(db, cid)
    if action == "reset":
        saved = instruction(db, cid)
        if saved:
            db.delete(saved)
        updated = {}
    elif action == "edit":
        if not correction.strip() or len(correction) > 240:
            raise ValueError("Nhập yêu cầu ngắn gọn trong 240 ký tự.")
        updated = preference_snapshot(memory([correction]))
        if not updated:
            raise ValueError("Chưa nhận ra mẫu, cấu hình, ngân sách hoặc nhu cầu.")
    elif action == "import" and confirmed and any(c.id == source for c in peers(db, cid)):
        if live and (current.get("opt_out") or customer_opted_out(db, source)):
            raise ValueError("Khách đã yêu cầu ngừng liên hệ.")
        # An operator-confirmed import may copy only structured preferences, never private notes.
        if live:
            current = recall(db, cid)
        origin = recall(db, source)
        if origin.get("opt_out") or current.get("opt_out"):
            raise ValueError("Khách đã yêu cầu ngừng liên hệ.")
        updated = preference_snapshot(origin)
        if not updated:
            raise ValueError("Hội thoại nguồn chưa có nhu cầu để nhập.")
        # The current conversation has priority, including explicit rejections.
        for group in [("models", "rejected"), ("target", "ceiling"), ("needs", "requirements")]:
            if any(k in current for k in group):
                for k in group:
                    updated.pop(k, None)
        updated.update(preference_snapshot(current))
    else:
        raise ValueError("Cần xác minh đúng khách và số điện thoại chung.")
    if current.get("opt_out"):
        updated["opt_out"] = True
    marker = boundary(db, cid)
    if not marker:
        marker = ConversationInternalNote(id=note_id(cid), conversation_id=cid, author="CitiLap Brain")
        db.add(marker)
    marker.created_at = utcnow()
    marker.note_text = json.dumps(updated, ensure_ascii=False)
    cancel_followups_for_conversation(db, conversation_id=cid, reason="MEMORY_CHANGED", commit=False)
    db.commit()
