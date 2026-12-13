"""Run a bounded Messenger trial for one existing thread, without starting global workers."""
import argparse
import json
from datetime import UTC, datetime, timedelta

import httpx

from app.autosale.schedule import is_account_in_active_hours
from app.config import settings
from app.connectors.meta_graph import _graph_get, _resolve_meta_page_conn, sync_meta_page_conversations_to_inbox
from app.core.engine import _as_utc, is_stop_all_enabled
from app.core.models import Account, Conversation, Message, Task, utcnow
from app.core.worker import AccountWorkerOrchestrator
from app.db import SessionLocal


def studio_open(handle):
    if handle is None:
        return True
    import _winapi

    return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT


def still_current(db, task, thread, payload):
    """Re-read Meta after generation. A new inbound, sale reply or failed read vetoes this send."""
    deadline = _as_utc(task.deadline_at)
    if (db.info.get("trial_task") != task.id or thread != payload.get("_trial_thread")
            or not deadline or utcnow() >= deadline or not studio_open(db.info.get("studio"))):
        return False
    conv = db.get(Conversation, task.conversation_id, populate_existing=True)
    if (not conv or conv.external_thread_id != thread or conv.account_id != task.account_id
            or conv.handoff_state != "AI_AUTO" or conv.sync_state != "READY"
            or conv.lead_outcome in ("WON", "LOST") or conv.context_version != task.expected_context_v
            or conv.handoff_version != task.expected_handoff_v):
        return False
    _, page, user = thread.split(":")
    conn, creds, error = _resolve_meta_page_conn(db, page)
    if (error or not conn or conn.id != payload["_trial_connection"] or conn.account_id != task.account_id
            or conn.external_id != page or creds.get("page_id") != page or conn.status != "CONNECTED"):
        return False
    result = _graph_get(f"{page}/conversations", dict(
        access_token=creds["page_token"], platform="messenger", user_id=user, limit=1,
        fields="messages.limit(1){id,from}",
    ))
    rows = result.get("data") or []
    if result.get("error") or len(rows) != 1:
        return False
    latest = (rows[0].get("messages") or {}).get("data") or []
    return (len(latest) == 1 and latest[0].get("id") == payload["_trial_mid"]
            and (latest[0].get("from") or {}).get("id") == user and utcnow() < deadline
            and studio_open(db.info.get("studio")))


def poll(db, client, worker, connection, cid, thread, start, end):
    from app.autosale.inbox_pro import customer_opted_out

    conv = db.get(Conversation, cid)
    acc = db.get(Account, conv.account_id) if conv else None
    conn, creds, error = _resolve_meta_page_conn(db, connection)
    if (error or not conn or not acc or conn.id != connection or conn.account_id != acc.id
            or conn.external_id != creds.get("page_id") or conn.status != "CONNECTED"
            or conv.external_thread_id != thread or conv.channel_type != "FANPAGE"
            or acc.channel_type != "FANPAGE" or acc.status != "ACTIVE" or acc.stop_flag
            or is_stop_all_enabled(db) or not is_account_in_active_hours(db, account_id=acc.id)[0]
            or acc.messenger_mode != "AI_AUTO" or conv.handoff_state != "AI_AUTO"
            or conv.sync_state != "READY" or conv.lead_outcome in ("WON", "LOST")
            or customer_opted_out(db, cid) or utcnow() >= end or not studio_open(db.info.get("studio"))):
        return "STOPPED"
    result = sync_meta_page_conversations_to_inbox(
        db, connection_id=connection, only_thread=thread, since_utc=start,
        limit_conversations=1, limit_messages_per_conv=10, client=client,
    )
    if not result["ok"]:
        return "READ_ERROR"
    if not result.get("task_id"):
        return "IDLE" if not result["imported_messages"] else "IMPORTED"
    task = db.get(Task, result["task_id"])
    last = db.query(Message).filter_by(conversation_id=cid).order_by(
        Message.created_at.desc(), Message.id.desc()).first()
    payload = json.loads(task.payload_json)
    if (task.status != "PENDING" or task.account_id != acc.id or task.conversation_id != cid
            or task.type != "MESSENGER_SEND" or task.origin != "AI" or not last
            or last.sender_origin != "CUSTOMER" or not start <= _as_utc(last.created_at) < end
            or not last.external_msg_id or last.content_text.strip() != payload.get("customer_text")
            or utcnow() >= end):
        return "STOPPED"
    task.deadline_at = end
    task.payload_json = json.dumps(dict(payload, _trial_mid=last.external_msg_id,
                                        _trial_thread=thread, _trial_connection=connection))
    db.commit()
    db.info["trial_task"] = task.id
    try:
        outcome = worker.run_account_tick(db, account_id=acc.id, only_task_id=task.id)
    except Exception:
        db.rollback()
        db.query(Task).filter_by(id=result["task_id"], status="SENDING").update({"status": "UNCERTAIN"})
        db.commit()
        raise
    finally:
        db.info.pop("trial_task", None)
    db.refresh(task)
    if task.status == "UNCERTAIN":
        return "UNCERTAIN"
    if task.status == "PENDING":
        db.query(Task).filter_by(id=task.id, status="PENDING").update({"status": "CANCELLED_STALE"})
        db.commit()
        return "SKIPPED"
    return "SENT" if outcome["ok"] and task.status == "SUCCEEDED" else task.status


def main():
    import _winapi

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("connection")
    parser.add_argument("conversation")
    parser.add_argument("--studio-pid", type=int, required=True)
    parser.add_argument("--since", type=datetime.fromisoformat, help="Approval time for new messages, including timezone")
    args = parser.parse_args()
    if args.since and (args.since.tzinfo is None or not utcnow() - timedelta(hours=2) < args.since <= utcnow()):
        parser.error("--since must be an aware past timestamp within the current two-hour trial")
    if settings.ai_provider_mode != "direct_9router" or settings.offline_test_mode or not settings.ninerouter_api_key:
        raise SystemExit("Live 9Router required")
    worker = AccountWorkerOrchestrator()
    worker.catalog_adapter.get_snapshot()
    if not worker.catalog_adapter.get_sellable_items():
        raise SystemExit("No verified stock")
    with SessionLocal() as db:
        thread = db.get(Conversation, args.conversation).external_thread_id
    studio = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, args.studio_pid)
    start = args.since.astimezone(UTC) if args.since else utcnow()
    end = start + timedelta(hours=2)
    print("START", start.isoformat(), "END", end.isoformat(), flush=True)
    with httpx.Client(timeout=12) as client:
        count = 0
        while utcnow() < end and studio_open(studio):
            with SessionLocal() as db:
                db.info["studio"] = studio
                status = poll(db, client, worker, args.connection, args.conversation, thread, start, end)
            if count % 12 == 0 or status != "IDLE":
                print(utcnow().isoformat(), status, flush=True)
            if status in ("STOPPED", "UNCERTAIN"):
                break
            count += 1
            if _winapi.WaitForSingleObject(studio, 5000) != _winapi.WAIT_TIMEOUT:
                break
    _winapi.CloseHandle(studio)
    print("END", utcnow().isoformat(), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Trial stopped: {type(exc).__name__}") from None
