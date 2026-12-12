"""Explicit customer stock requests. Only a human can create an unsent draft."""
from datetime import timedelta

from app.autosale.advisor_memory import after, boundary, recall
from app.brain.sales_brain import review
from app.brain.sales_coach import ranked
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account, Conversation, ConversationInboxState, ConversationTagAssignment as Tag, Message, utcnow,
)
from app.sales_insights import digest, eligible_request, watch_key, within_budget

WATCH = "stock_wait_v48"
DONE = "stock_drafted_v48"


def recent_request(db, cid):
    msg = (db.query(Message).filter(Message.conversation_id == cid, Message.sender_origin == "CUSTOMER")
           .order_by(Message.created_at.desc(), Message.id.desc()).first())
    if not msg or not after(msg.created_at, utcnow() - timedelta(days=30)):
        return None
    marker = boundary(db, cid)
    return None if marker and not after(msg.created_at, marker.created_at) else msg


def tag_for(db, cid):
    return db.query(Tag).filter(Tag.conversation_id == cid, Tag.tag_key.in_([WATCH, DONE]),
                                Tag.id.startswith("sw48_")).first()


def state(db, conv, facts, latest, choices, stale):
    tag = tag_for(db, conv.id)
    active = bool(tag and tag.tag_key == WATCH)
    possible = eligible_request(facts, latest, conv.lead_outcome)
    msg = recent_request(db, conv.id) if possible else None
    key = watch_key(conv.id, msg.id, facts) if msg and msg.content_text == latest else None
    same = bool(tag and tag.id == key)
    return dict(active=active, expired=active and not same, done=same and not active,
                can_watch=bool(key and not active and not same and not stale
                               and not any(within_budget(facts, i.price_vnd) for i in choices)))


def match(db, conv, snap, tag=None):
    if conv.lead_outcome in ("WON", "LOST") or conv.sync_state != "READY" or not snap:
        return None
    account = db.get(Account, conv.account_id)
    if not account or account.stop_flag or account.status != "ACTIVE":
        return None
    msg = recent_request(db, conv.id)
    if not msg:
        return None
    facts = recall(db, conv.id)
    if not eligible_request(facts, msg.content_text, conv.lead_outcome):
        return None
    key = watch_key(conv.id, msg.id, facts)
    if tag and (tag.id != key or tag.tag_key != WATCH):
        return None
    plan, choices = ranked(facts, msg.content_text, list(snap.items_by_sku.values()))
    item = next((it for it in choices if within_budget(facts, it.price_vnd)), None)
    return key, plan, item


def offer(conv, plan, item):
    price = f"{item.price_vnd:,}".replace(",", ".")
    draft = (f"Dạ, bên CitiLap hiện có {item.model_name} ({item.specs_summary}) giá {price}đ. "
             "Mình còn quan tâm mẫu này để em gửi thêm thông tin máy thực tế không ạ?")
    fp = item.commercial_fingerprint()
    if len(draft) > 1000 or review(plan, draft, [fp])["route"] != "auto":
        return None
    return dict(cid=conv.id, version=conv.context_version, customer=conv.customer_name or "Khách",
                channel=conv.channel_type, sku=item.sku, draft=draft,
                signature=digest(conv.id, conv.context_version, fp, draft))


def alerts(db, adapter):
    if is_stop_all_enabled(db):
        return dict(items=[], paused=True)
    rows = (db.query(Tag, Conversation).join(Conversation, Conversation.id == Tag.conversation_id)
            .filter(Tag.tag_key == WATCH, Tag.id.startswith("sw48_"),
                    Tag.created_at >= utcnow() - timedelta(days=30))
            .order_by(Tag.created_at).all())
    if not rows:
        return dict(items=[], watching=0)
    snap = adapter.prepare_snapshot()
    if not snap or adapter.is_stale():
        return dict(items=[], stale=True)
    items = []
    watching = 0
    for tag, conv in rows:
        hit = match(db, conv, snap, tag)
        if not hit:
            continue
        watching += 1
        if hit[2] and (preview := offer(conv, hit[1], hit[2])):
            items.append(preview)
    if adapter.is_stale():
        return dict(items=[], stale=True)
    return dict(items=items, watching=watching)


def update_watch(db, adapter, cid, version, action, signature=""):
    from app.autosale.inbox_pro import save_conversation_ai_draft

    # Refresh before taking any row lock. A preview price is never authoritative.
    snap = adapter.prepare_snapshot(force_refresh=action == "draft") if action != "cancel" else None
    claimed = db.query(Conversation).filter(
        Conversation.id == cid, Conversation.context_version == version,
    ).update({Conversation.id: Conversation.id}, synchronize_session=False)
    if claimed != 1:
        raise ValueError("Hội thoại đã thay đổi. Hãy tải lại.")
    conv = db.get(Conversation, cid, populate_existing=True)
    tag = tag_for(db, cid)
    if action == "cancel" and tag and tag.tag_key == WATCH:
        db.delete(tag)
        db.commit()
        return
    if not snap or adapter.is_stale() or is_stop_all_enabled(db, for_share=True):
        raise ValueError("Kho chưa cập nhật hoặc hệ thống đang tạm dừng.")
    hit = match(db, conv, snap, tag if action == "draft" else None)
    if not hit:
        raise ValueError("Cần yêu cầu báo hàng mới, đúng mẫu và còn hiệu lực.")
    key, plan, item = hit
    if action == "watch" and not item and not (tag and (tag.id == key or tag.tag_key == WATCH)):
        if tag:
            db.delete(tag)
            db.flush()
        db.add(Tag(id=key, conversation_id=cid, tag_key=WATCH, tag_label="Chờ máy về", tag_color="#0284c7"))
    elif action == "draft" and item and tag and tag.tag_key == WATCH:
        preview = offer(conv, plan, item)
        if not preview or preview["signature"] != signature or adapter.is_stale():
            raise ValueError("Thông tin kho đã thay đổi. Hãy xem lại giá và cấu hình.")
        existing = db.query(ConversationInboxState).filter(
            ConversationInboxState.conversation_id == cid).with_for_update().first()
        if existing and existing.ai_draft_text:
            raise ValueError("Đã có nháp AI. Hãy xử lý nháp hiện tại trước.")
        save_conversation_ai_draft(db, cid, draft_text=preview["draft"], context_version=version, commit=False)
        tag.tag_key = DONE
        tag.tag_label = "Đã tạo nháp báo hàng"
        tag.tag_color = "#15803d"
    else:
        raise ValueError("Yêu cầu đã xử lý hoặc kho đã thay đổi.")
    db.commit()
