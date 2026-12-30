"""Read-only Native/Bridge ID comparison. Run from bridge with python -m scripts.native_history_audit --port PORT."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
import sqlite3

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.connectors.ctdozlite_supervisor import _is_link_or_junction, validate_safe_home
from app.connectors.zalo_ownership import classify_all_enabled_zalo_sessions
from app.core.models import ChannelType, Conversation, ConversationContext, Message, MessageContent
from app.db import SessionLocal


def audit(db: Session, port: int) -> dict[str, int]:
    owners = [o for o in classify_all_enabled_zalo_sessions(db).values()
              if o.allows_managed_supervisor and o.port == port]
    if len(owners) != 1:
        raise ValueError("Expected one managed owner")
    owner = owners[0]
    folder = validate_safe_home(port) / "accounts"
    path = folder / f"{owner.uin}_history.db"
    if _is_link_or_junction(folder) or _is_link_or_junction(path) or not path.is_file():
        raise ValueError("Unsafe or missing history")
    counts = Counter(dict(native=0, matched=0, missing=0, binding_conflict=0,
                          sender_conflict=0, missing_sender=0, missing_group=0,
                          missing_person=0, missing_unknown=0, missing_in=0, missing_out=0))
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as native:
        native.execute("BEGIN")
        if native.execute("SELECT value FROM storage_meta WHERE key='owner_uin'").fetchone() != (owner.uin,):
            raise ValueError("Wrong history owner")
        cursor = native.execute(
            "SELECT m.thread_id,m.msg_id,m.sender_id,m.is_outgoing,t.is_group "
            "FROM messages m LEFT JOIN threads t ON t.thread_id=m.thread_id"
        )
        while batch := cursor.fetchmany(500):
            rows = (
                db.query(Message.external_msg_id, Conversation.external_thread_id,
                         ConversationContext.native_thread_id, ConversationContext.peer_kind,
                         ConversationContext.provider, MessageContent.sender_id)
                .join(Conversation, Message.conversation_id == Conversation.id)
                .outerjoin(ConversationContext, ConversationContext.conversation_id == Conversation.id)
                .outerjoin(MessageContent, MessageContent.message_id == Message.id)
                .filter(Message.account_id == owner.account_id, Conversation.account_id == owner.account_id,
                        Message.channel_type == ChannelType.ZALO.value, Conversation.channel_type == ChannelType.ZALO.value,
                        Message.external_msg_id.in_([row[1] for row in batch]))
            )
            known = {row[0]: row for row in rows}
            for tid, mid, sender, outgoing, group in batch:
                counts["native"] += 1
                if mid not in known:
                    counts["missing"] += 1
                    counts["missing_out" if outgoing else "missing_in"] += 1
                    counts[{0: "missing_person", 1: "missing_group"}.get(group, "missing_unknown")] += 1
                    continue
                _, external, thread, kind, provider, uid = known[mid]
                if (external != f"zalo:{owner.connection_id}:{tid}" or thread != tid or provider != "ctdozlite"
                        or (group is not None and kind != ("GROUP" if group else "PERSON"))):
                    counts["binding_conflict"] += 1
                    continue
                counts["matched"] += 1
                if not outgoing and sender and sender != uid:
                    counts["sender_conflict" if uid else "missing_sender"] += 1
    if classify_all_enabled_zalo_sessions(db).get(owner.connection_id) != owner:
        raise ValueError("Owner changed during audit")
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    try:
        with SessionLocal() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION READ ONLY"))
            print(json.dumps(audit(session, args.port), sort_keys=True))
    except Exception as exc:
        raise SystemExit(f"Audit aborted ({type(exc).__name__})") from None
