"""Every Meta message ID in a text-plus-images dispatch belongs to our own echo."""
import json

from app.connectors.meta_graph import ingest_meta_webhook_payload
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.models import (
    Account, ChannelType, Conversation, ExternalConnection, HandoffState,
    Message, SenderOrigin, Task, TaskOrigin, TaskStatus, TaskType, utcnow,
)


def test_secondary_image_echo_keeps_ai_ownership(db_session):
    account_id = "acc_meta_qa_echo"
    db_session.add(Account(id=account_id, name="QA", channel_type=ChannelType.FANPAGE.value))
    db_session.flush()
    db_session.add(ExternalConnection(
        id="qa_echo_conn", connector_type="meta_page", label="QA", external_id="qa_echo",
        account_id=account_id, enabled=True, status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"page_id": "qa_echo", "page_token": "qa"}),
        created_at=utcnow(), updated_at=utcnow(),
    ))
    conv = Conversation(
        id="qa_echo_conv", account_id=account_id, channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:qa_echo:qa_customer", handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1, context_version=1, created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.flush()
    db_session.add(Message(
        id="qa_echo_local", conversation_id=conv.id, account_id=account_id,
        channel_type=ChannelType.FANPAGE.value, external_msg_id="qa_text_mid",
        sender_origin=SenderOrigin.AI.value, source_id="br:meta:qa_echo_task",
        content_text="QA\n[Ảnh đính kèm: QA](/api/media/files/qa_asset)", created_at=utcnow(),
    ))
    db_session.add(Task(
        id="qa_echo_task", account_id=account_id, conversation_id=conv.id, origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.SUCCEEDED.value, idempotency_key="qa_echo_task",
        payload_json=json.dumps({"local_message_id": "qa_echo_local", "sent_meta_message_ids": ["qa_text_mid", "qa_image_mid"]}),
        created_at=utcnow(),
    ))
    db_session.commit()
    result = ingest_meta_webhook_payload(db_session, {"entry": [{"id": "qa_echo", "messaging": [{
        "sender": {"id": "qa_echo"}, "recipient": {"id": "qa_customer"},
        "message": {"mid": "qa_image_mid", "is_echo": True, "attachments": [{
            "type": "image", "payload": {"url": "https://example.com/qa.png"},
        }]},
    }]}]})
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    assert result["ingested_messages"] == 0
