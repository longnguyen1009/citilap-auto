"""Offline connector ownership, replay and metadata checks."""
import json

import httpx
import pytest
from test_inbox_qa_attachments import _seed_meta_page_env

from app.connectors.meta_graph import (
    audit_meta_page_missed_messages,
    ingest_meta_webhook_payload,
    sync_meta_page_conversations_to_inbox,
)
from app.connectors.oa_tiktok import ingest_tiktok_webhook_payload
from app.connectors.pancake_chat import ingest_pancake_webhook_payload, sync_pancake_to_inbox_and_kb
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.models import (
    Account, Conversation, ConversationContext, ExternalConnection, Message, MessageContent, PageInboundReceipt, Task,
)
from app.transport.chatwoot import ChatwootClient, pull_recent_conversations_from_chatwoot


def test_tiktok_requires_one_matching_business_and_keeps_customer_separate(db_session):
    db = db_session
    for n in ("A", "B"):
        db.add(Account(id=n, channel_type="TIKTOK"))
        db.flush()
        db.add(ExternalConnection(id=f"tt-{n}", connector_type="tiktok_business", external_id=f"shop-{n}", account_id=n))
    db.commit()
    payload = {"user_openid": "buyer", "event_id": "evt", "content": {"conversation_id": "thread", "text": "Hi"}}
    for extra in ({}, {"recipient_id": "unknown"}, {"business_id": "shop-A", "connection_id": "tt-B"}):
        assert ingest_tiktok_webhook_payload(db, {**payload, **extra})["ingested"] == 0
    assert not db.query(Conversation).count()
    for n in ("B", "A"):
        event = {**payload, "business_id": f"shop-{n}"}
        result = ingest_tiktok_webhook_payload(db, event)
        conv = db.get(Conversation, result["conversation_id"])
        assert (conv.account_id, conv.external_thread_id) == (n, f"tiktok:shop-{n}:thread")
        assert ingest_tiktok_webhook_payload(db, event)["duplicate"]
        msg = db.query(Message).filter_by(conversation_id=conv.id).one()
        content = db.get(MessageContent, msg.id)
        assert content.sender_id == "buyer" and json.loads(content.metadata_json)["connection_id"] == f"tt-{n}"
    db.get(ExternalConnection, "tt-B").enabled = False
    db.commit()
    assert not ingest_tiktok_webhook_payload(db, {**payload, "event_id": "evt2", "recipient_id": "shop-B"})["ingested"]
    assert db.query(Message).count() == db.query(Conversation).count() == 2


def test_chatwoot_history_respects_inbox_account_thread_and_message_boundaries(db_session):
    db = db_session
    db.add(Conversation(id="bound", account_id="acc_sale_1", channel_type="PERSONAL",
                        external_thread_id="buyer", chatwoot_conversation_id=10))
    db.commit()
    rows = [
        {"id": 10, "inbox_id": 102}, {"id": 11, "inbox_id": 999}, {"id": 12},
        {"id": 13, "inbox_id": 101, "contact_inbox": {"source_id": "buyer"}},
        {"id": 14, "inbox_id": 101, "account_id": 2}, {"id": 15, "inbox_id": 101, "inbox": {"id": 102}},
        {"id": "16", "inbox_id": "102", "contact_inbox": {"source_id": "buyer", "inbox_id": 102}},
        {"id": 17, "inbox_id": 101, "meta": {"sender": {"identifier": "other"}}},
    ]
    requests = []

    def respond(request):
        path = request.url.path
        if path.endswith("/inboxes"):
            return httpx.Response(200, json={"payload": [{"id": 101}, {"id": 102}]})
        if path.endswith("/conversations"):
            return httpx.Response(200, json={"data": {"payload": rows}})
        cid = int(path.split("/")[-2])
        requests.append(cid)
        msg = {"id": str(cid * 10), "message_type": "incoming", "content": "Hi", "sender": {"id": 33}}
        return httpx.Response(200, json={"payload": [
            msg, msg, {**msg, "id": 8, "conversation_id": 10}, {**msg, "id": 9, "account_id": 2},
            {**msg, "id": 11, "inbox_id": 999}, {**msg, "id": True}, {**msg, "id": 12, "private": True},
        ]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        cw = ChatwootClient(base_url="https://chatwoot.test", api_token="test", chatwoot_account_id=1,
                            dry_run=False, http_client=client)
        for expected in (2, 0):
            result = pull_recent_conversations_from_chatwoot(db, chatwoot_client=cw, max_pages=1)
            assert result["messages_imported"] == result["conversations_imported"] == expected
    assert requests == [16, 17, 16, 17]
    assert {(m.chatwoot_message_id, m.account_id) for m in db.query(Message)} == {(160, "acc_sale_2"), (170, "acc_sale_1")}
    assert db.get(Conversation, "bound").chatwoot_conversation_id == 10
    for content in db.query(MessageContent):
        meta = json.loads(content.metadata_json)
        assert meta["is_historical"] and meta["source_provider"] == "chatwoot" and content.sender_id == "33"
    assert db.query(MessageContent).count() == 2 and not db.query(Task).count()


@pytest.fixture
def page(db_session):
    db = db_session
    _seed_meta_page_env(db, page_id="123", messenger_mode="HUMAN_ONLY")
    db.add(Account(id="custom-pk", channel_type="FANPAGE"))
    db.flush()
    db.add(ExternalConnection(id="pk", connector_type="pancake_chat", account_id="custom-pk", external_id="123",
                              credentials_encrypted=encrypt_credentials_dict({"page_id": "123", "page_access_token": "test"})))
    db.commit()
    return db


def _meta(db, mid, *, echo=False, peer="buyer"):
    return ingest_meta_webhook_payload(db, {"entry": [{"id": "123", "messaging": [{
        "sender": {"id": "123" if echo else peer}, "recipient": {"id": peer if echo else "123"},
        "message": {"mid": mid, "is_echo": echo, "text": "Hi", "reply_to": {"mid": "original"}},
    }]}]})


def _pancake(db, mid, **fields):
    return ingest_pancake_webhook_payload(db, {
        "page_id": "123", "conversation_id": "pk-thread", "customer_name": "Same", **fields,
        "message": {"id": f"pk-{mid}", "facebook_message_id": mid, "from": {"id": "buyer"},
                    "text": "Hi", "reply_to_id": "original"},
    })


@pytest.mark.parametrize("first,second", [(_meta, _pancake), (_pancake, _meta)])
def test_crossed_webhooks_keep_original_owner_and_remember_proven_thread(page, first, second):
    db = page
    first(db, "shared")
    owner = db.query(Conversation).one()
    route = owner.id, owner.external_thread_id, owner.account_id
    ctx = db.get(ConversationContext, owner.id)
    identity = ctx.provider, ctx.native_thread_id
    second(db, "shared")
    assert db.query(PageInboundReceipt).one().conversation_id == owner.id
    assert db.query(Message).one().conversation_id == owner.id
    assert db.query(ConversationContext).one().conversation_id == owner.id
    assert (ctx.provider, ctx.native_thread_id) == identity
    first(db, "another")
    second(db, "different")
    second(db, "different")
    assert db.query(Conversation).one() is owner and (owner.id, owner.external_thread_id, owner.account_id) == route
    assert db.query(Message).count() == db.query(PageInboundReceipt).count() == db.query(MessageContent).count() == 3
    assert {(m.account_id, m.conversation_id) for m in db.query(Message)} == {(owner.account_id, owner.id)}
    refs = [json.loads(c.metadata_json) for c in db.query(MessageContent)]
    assert {(r["source_provider"], r["connection_id"]) for r in refs} == {("meta_page", "conn_123"), ("pancake_chat", "pk")}
    assert all(r["page_id"] == "123" and r["reply_to_id"] == "original" for r in refs)
    assert all(r["external_thread_id"] == route[1] for r in refs if r["native_message_id"] == "shared")


@pytest.mark.parametrize("meta_first", [True, False])
def test_explicit_page_scoped_peer_can_link_different_messages(page, meta_first):
    if meta_first:
        _meta(page, "one")
    _pancake(page, "two", psid="buyer")
    if not meta_first:
        _meta(page, "one")
    owner = page.query(Conversation).one()
    assert owner.account_id == ("acc_meta_123" if meta_first else "custom-pk")
    assert page.query(Message).filter_by(conversation_id=owner.id, account_id=owner.account_id).count() == 2


def test_equal_names_text_and_unverified_ids_cannot_link_threads_or_echoes(page):
    _meta(page, "one")
    owner = page.query(Conversation).one()
    owner.customer_name = "Same"
    page.commit()
    _pancake(page, "two", customer_id="buyer")
    _pancake(page, "one", page_id="124")
    assert page.query(Conversation).count() == 3
    for mid in ("sale1", "sale2"):
        assert _meta(page, mid, echo=True)["ingested_messages"] == 1
    assert _meta(page, "sale2", echo=True)["ingested_messages"] == 0
    assert page.query(Message).filter_by(conversation_id=owner.id).count() == 3


@pytest.mark.parametrize("provider", ["meta", "pancake", "audit"])
def test_poll_finds_owner_before_adding_older_messages(page, provider):
    db = page
    (_meta if provider == "pancake" else _pancake)(db, "shared")
    owner = db.query(Conversation).one()
    peer = {"id": "buyer", "name": "Same"}
    messages = [{"id": mid, "facebook_message_id": mid, "from": peer, "message": "Hi",
                 "created_time": "2020-01-01T00:00:00Z", "inserted_at": "2020-01-01T00:00:00Z"}
                for mid in ("shared", "older")]

    def respond(request):
        if provider == "pancake":
            data = {"messages": messages} if request.url.path.endswith("/messages") else {"conversations": [{"id": "pk-thread"}]}
        else:
            data = {"data": [{"id": "thread", "senders": {"data": [peer]}, "participants": {"data": [peer]},
                               "messages": {"data": messages}}]}
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for expected in (1, 0):
            if provider == "pancake":
                result = sync_pancake_to_inbox_and_kb(db, connection_id="pk", client=client, also_ingest_kb=False)
                assert result["messages_imported"] == expected
            elif provider == "audit":
                result = audit_meta_page_missed_messages(db, connection_id="conn_123", client=client, backfill=True)
                assert result["backfilled_count"] == result["missed_count"] == expected
            else:
                result = sync_meta_page_conversations_to_inbox(db, connection_id="conn_123", client=client)
                assert result["imported_messages"] == expected
    assert db.query(Conversation).one() is owner
    assert db.query(Message).filter_by(account_id=owner.account_id, conversation_id=owner.id).count() == 2
    assert sum(json.loads(c.metadata_json)["is_historical"] for c in db.query(MessageContent)) == 1
    assert not db.query(Task).count()
