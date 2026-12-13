"""Conversation-scoped preference overrides. Keep one replaceable, internal Sale note per thread."""
import hashlib
import json
from datetime import UTC

from app.brain.sales_brain import memory
from app.core.models import Conversation, ConversationInternalNote, CustomerPhoneIdentity, Message, utcnow


def note_id(cid):
    return "pref_" + hashlib.sha256(cid.encode()).hexdigest()[:56]


def boundary(db, cid):
    row = db.get(ConversationInternalNote, note_id(cid))
    return row if row and row.conversation_id == cid and row.author == "CitiLap Brain" else None


def after(ts, cutoff):
    def aware(value):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware(ts) > aware(cutoff)


def recall(db, cid):
    marker = boundary(db, cid)
    query = db.query(Message.content_text).filter(Message.conversation_id == cid, Message.sender_origin == "CUSTOMER")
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


def replace(db, cid, version, action, correction="", source="", confirmed=False):
    from app.autosale.followups import cancel_followups_for_conversation
    from app.autosale.inbox_pro import clear_conversation_ai_draft, customer_opted_out
    from app.config import settings
    from app.laptop_advisor import preference_snapshot

    # Conditional write also serializes editors on SQLite, where FOR UPDATE is ignored.
    claimed = db.query(Conversation).filter(
        Conversation.id == cid, Conversation.context_version == version,
    ).update({Conversation.context_version: Conversation.context_version + 1}, synchronize_session=False)
    if claimed != 1:
        raise ValueError("Hội thoại đã thay đổi. Hãy tải lại trước khi sửa.")
    live = settings.ai_provider_mode in ("direct_9router", "cloud_ai")
    current = {"opt_out": customer_opted_out(db, cid)} if live else recall(db, cid)
    if action == "reset":
        updated = {}
    elif action == "edit":
        if not correction.strip() or len(correction) > 240:
            raise ValueError("Nhập yêu cầu ngắn gọn trong 240 ký tự.")
        if live:
            from app.ai.client import redact_pii
            from app.brain.customer_profiles import clean_profile_text
            from app.brain.learner import secret_hits

            note = clean_profile_text(redact_pii(correction), 240)
            if not note or secret_hits(note):
                raise ValueError("Ghi chú trống hoặc chứa dữ liệu nhạy cảm.")
            updated = {"owner_note": note}
        else:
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
    clear_conversation_ai_draft(db, cid, commit=False)
    cancel_followups_for_conversation(db, conversation_id=cid, reason="MEMORY_CHANGED", commit=False)
    db.commit()
