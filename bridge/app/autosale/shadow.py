"""One owner-requested preview. Only the model usage audit is persisted."""
from app.ai.client import StatelessAIOrchestrator
from app.autosale.advisor_memory import after
from app.autosale.inbox_pro import (
    build_conversation_history_with_profile, build_living_customer_memory, customer_opted_out,
)
from app.autosale.stock_watch import WATCH, match, recent_request, tag_for
from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.models import Account, Conversation, DiscoveredPost, FollowUpSchedule, Message, utcnow


def preview(db, adapter, purpose, source_id):
    blocked = {"ok": False, "error": "SHADOW_INELIGIBLE"}
    if is_stop_all_enabled(db) or purpose not in ("stock", "followup", "group"):
        return blocked
    history, memory = [], {}
    if purpose == "group":
        post = db.get(DiscoveredPost, source_id)
        if not post or post.status != "SHADOW_LOGGED" or not post.assigned_account_id:
            return blocked
        acc = db.get(Account, post.assigned_account_id)
        if not acc or acc.group_mode != "SHADOW":
            return blocked
        entity, text = "group:" + post.id, post.content_text
        instruction = "Xem xét bình luận công khai cho bài Group. Không tiết lộ thông tin cá nhân."
    else:
        schedule = None
        if purpose == "followup":
            schedule = db.query(FollowUpSchedule).filter(
                FollowUpSchedule.id == source_id, FollowUpSchedule.status == "SCHEDULED",
                FollowUpSchedule.due_at <= utcnow(),
            ).first()
            if not schedule:
                return blocked
        entity = schedule.conversation_id if schedule else source_id
        conv = db.get(Conversation, entity)
        if (not conv or conv.handoff_state not in ("AI_DRAFT", "AI_AUTO") or conv.sync_state != "READY"
                or conv.lead_outcome in ("WON", "LOST") or customer_opted_out(db, entity)):
            return blocked
        acc = db.get(Account, conv.account_id)
        latest = recent_request(db, entity)
        if not latest or not acc or acc.messenger_mode not in ("AI_AUTO", "AI_DRAFT"):
            return blocked
        if schedule:
            if schedule.account_id != acc.id or after(latest.created_at, schedule.created_at):
                return blocked
            instruction = "Đánh giá có nên chăm sóc lại khách đang im lặng. Tin khách là lịch sử."
        else:
            tag = tag_for(db, entity)
            if not tag or tag.tag_key != WATCH or not match(db, conv, adapter.prepare_snapshot(), tag):
                return blocked
            instruction = "Đánh giá yêu cầu báo hàng cũ. Chỉ đề xuất khi có máy phù hợp còn hàng."
        text = latest.content_text
        versions = conv.context_version, conv.handoff_version
        rows = db.query(Message).filter_by(account_id=acc.id, conversation_id=entity).order_by(
            Message.created_at.desc(), Message.id.desc()).limit(settings.ai_recent_messages_limit).all()
        history = build_conversation_history_with_profile(db, entity, rows, include_profile=False)
        memory = build_living_customer_memory(db, conv)
    snapshot = adapter.prepare_snapshot()
    if not text or acc.stop_flag or acc.status != "ACTIVE" or not snapshot or adapter.is_stale():
        return blocked
    account_id, persona = acc.id, acc.persona_id or "sale_1"
    db.rollback()
    ok, result, error = StatelessAIOrchestrator().execute_autonomous_chat_reply(
        db, account_id=account_id, entity_id=entity, persona_id=persona,
        customer_text=text, conversation_history=history, customer_memory=memory, catalog_adapter=adapter,
        sale_instruction=instruction + " Chỉ thử nháp. Tự chọn máy hoặc chờ nếu chưa phù hợp.",
    )
    if not ok or not result:
        return {"ok": False, "error": error}
    db.refresh(acc)
    fresh = adapter.prepare_snapshot()
    if (is_stop_all_enabled(db) or acc.stop_flag or acc.status != "ACTIVE" or adapter.is_stale()
            or not fresh or snapshot.snapshot_version != fresh.snapshot_version):
        return blocked
    if purpose == "stock" and result["decision"] in ("reply", "draft") and (
            not result["referenced_skus"] or result.get("sap_ve_skus")):
        return blocked
    if purpose == "group":
        db.refresh(post)
        if (acc.group_mode != "SHADOW" or post.assigned_account_id != acc.id
                or post.status != "SHADOW_LOGGED" or post.content_text != text):
            return blocked
    else:
        db.refresh(conv)
        if schedule:
            db.refresh(schedule)
            if schedule.status != "SCHEDULED":
                return blocked
        else:
            tag = tag_for(db, entity)
            if not tag or not match(db, conv, fresh, tag):
                return blocked
        if (conv.account_id != acc.id or conv.lead_outcome in ("WON", "LOST")
                or conv.handoff_state not in ("AI_DRAFT", "AI_AUTO") or conv.sync_state != "READY"
                or (conv.context_version, conv.handoff_version) != versions or customer_opted_out(db, entity)):
            return blocked
    return {"ok": True, "mode": "SHADOW", "decision": result["decision"],
            "draft": result["reply_text"] if result["decision"] in ("reply", "draft") else "",
            "skus": result["referenced_skus"]}
