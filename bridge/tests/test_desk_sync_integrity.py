"""Offline checks for replay, savepoints, and account-scoped Zalo metadata."""
import json

from test_desk_zalo_sync import _bind_fake_desk, _new_state

from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox
from app.core import desk_sync
from app.core.models import Conversation, ConversationInboxState, Message, MessageContent


def test_savepoint_broadcast_waits_for_outer_commit(db_session, monkeypatch):
    published = []
    monkeypatch.setattr(desk_sync, "_publish_event_dict", lambda ev: published.append(ev["entity_id"]))

    def emit(name):
        desk_sync.record_desk_sync_event(db_session, event_type="message.updated", entity_id=name)

    emit("outer")
    with db_session.begin_nested():
        emit("nested")
    assert not published
    savepoint = db_session.begin_nested()
    emit("discard")
    savepoint.rollback()
    assert not published
    db_session.commit()
    assert published == ["outer", "nested"]
    with db_session.begin_nested():
        emit("rolled-back")
    db_session.rollback()
    db_session.commit()
    assert published == ["outer", "nested"]


def test_zalo_replay_ownership_and_read_state(db_session, monkeypatch):
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="222", version="0.2.0-beta"))

    def push(*items):
        return sync_zalo_messages_to_inbox(
            db_session, connection_id=cid, raw_messages=list(items), allow_desk_push=True,
        )

    original = {"threadId": "333001", "msgId": "501", "text": "hello", "isSelf": False}
    assert push(original)["imported_messages"] == 1
    message = db_session.query(Message).filter_by(external_msg_id="501").one()
    state = db_session.get(ConversationInboxState, message.conversation_id)
    before = state.unread_count
    other = dict(original, threadId="333002", imageUrl="https://cdn.example.org/wrong.jpg")
    assert push(other)["enriched_messages"] == 0
    assert db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:333002").count() == 0
    assert push(dict(original, isSelf=True, imageUrl=other["imageUrl"]))["enriched_messages"] == 0
    late = dict(original, replyToId="499")
    assert push(late)["enriched_messages"] == 1
    assert push(late)["enriched_messages"] == 0
    db_session.refresh(state)
    assert state.unread_count == before
    content = db_session.get(MessageContent, message.id)
    assert json.loads(content.metadata_json)["reply_to_id"] == "499"
    assert not json.loads(content.media_urls_json)


def test_large_album_replay_valid_json(db_session, monkeypatch):
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="222", version="0.2.0-beta"))
    sync_zalo_messages_to_inbox(db_session, connection_id=cid, allow_desk_push=True,
                               raw_messages=[{"threadId": "333", "msgId": "1", "text": "album"}])
    message = db_session.query(Message).filter_by(external_msg_id="1").one()
    album = [{"url": "https://cdn.example.org/" + str(i) + "a" * 950 + ".jpg", "kind": "IMAGE"}
             for i in range(12)]
    result = desk_sync.merge_late_message_metadata(db_session, message=message, attachments=album, commit=True)
    assert result["updated"]
    content = db_session.get(MessageContent, message.id)
    assert len(json.loads(content.metadata_json)["attachments"]) == 12
    ev = db_session.get(desk_sync.DeskSyncEvent, result["sync_cursor"])
    assert json.loads(ev.payload_json)["message_id"] == message.id
    assert json.loads(ev.payload_json)["refresh_required"]
    assert not desk_sync.merge_late_message_metadata(db_session, message=message, attachments=album)["updated"]


def test_restricted_realtime_hides_embedded_media_without_mutating_owner_event():
    from app.core.desk_collab import DeskPrincipal, filter_and_sanitize_sync_event_for_principal

    user = DeskPrincipal("id", "sale", "Sale", "SALE", "session", allowed_account_ids=("alpha",),
                         account_scope_restricted=True, permissions={"view": True})
    url = "https://cdn.example.org/private.png"
    event = {"event_type": "message.created", "account_id": "alpha", "data": {
        "content_text": f"note [Ảnh đính kèm: A]({url})", "caption_text": f"[Tệp đính kèm]({url})",
        "attachments": [{"url": url}], "media_urls": [url], "reply_to": {"url": url},
    }}
    safe = filter_and_sanitize_sync_event_for_principal(None, event, user)
    assert safe and "note" in safe["data"]["content_text"]
    assert url not in json.dumps(safe)
    assert event["data"]["media_urls"] == [url]
    assert filter_and_sanitize_sync_event_for_principal(None, dict(event, account_id="beta"), user) is None


def test_late_read_requires_exact_message_after_manual_unread(db_session, monkeypatch):
    from datetime import timedelta

    from app.autosale.inbox_pro import mark_conversation_unread
    from app.core.models import utcnow

    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="222", version="0.2.0-beta"))
    sync_zalo_messages_to_inbox(db_session, connection_id=cid, allow_desk_push=True,
                               raw_messages=[{"threadId": "333", "msgId": "1", "text": "hello"}])
    msg = db_session.query(Message).filter_by(external_msg_id="1").one()
    mark_conversation_unread(db_session, msg.conversation_id, manual=True, commit=True)
    for seen in (None, "other"):
        result = desk_sync.apply_late_read_watermark(
            db_session, conversation_id=msg.conversation_id, read_at=utcnow() + timedelta(seconds=1),
            last_seen_message_id=seen,
        )
        assert not result["updated"]
        assert db_session.get(ConversationInboxState, msg.conversation_id).is_unread


def test_two_zalo_accounts_share_provider_ids_but_not_media_or_watermarks(db_session, monkeypatch):
    from app.autosale.inbox_pro import mark_conversation_read, mark_conversation_unread

    first = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="111", version="0.2.0-beta"))
    second = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="222", version="0.2.0-beta"), port=17891)
    raw = {"threadId": "333", "msgId": "555", "text": "same", "isSelf": False}
    for cid in (first, second):
        result = sync_zalo_messages_to_inbox(db_session, connection_id=cid, allow_desk_push=True,
                                             raw_messages=[raw, raw])
        assert result["imported_messages"] == result["deduped_messages"] == 1
    sync_zalo_messages_to_inbox(db_session, connection_id=first, allow_desk_push=True,
                               raw_messages=[dict(raw, imageUrl="https://cdn.example.org/first.jpg")])
    a, b = db_session.query(Message).filter_by(external_msg_id="555").order_by(Message.account_id).all()
    assert a.account_id != b.account_id and a.conversation_id != b.conversation_id
    assert json.loads(db_session.get(MessageContent, a.id).media_urls_json) == ["https://cdn.example.org/first.jpg"]
    assert not json.loads(db_session.get(MessageContent, b.id).media_urls_json)
    old = mark_conversation_unread(db_session, b.conversation_id, commit=True)
    fresh = mark_conversation_unread(db_session, b.conversation_id, commit=True)
    stale = mark_conversation_read(db_session, b.conversation_id, last_seen_message_id=b.id,
                                   expected_unread_version=old["unread_version"])
    assert stale["stale"] and stale["is_unread"]
    assert mark_conversation_read(db_session, b.conversation_id, last_seen_message_id=b.id,
                                  expected_unread_version=fresh["unread_version"])["marked_read"]
    assert db_session.get(ConversationInboxState, a.conversation_id).is_unread
