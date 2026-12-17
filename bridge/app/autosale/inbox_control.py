"""Per-account restrictions, independent of the existing account and conversation permissions."""
import json
from datetime import UTC
from hashlib import sha256
from uuid import uuid4

from app.core.models import Account, AuditLog, Message, SystemFlag, utcnow

MODES = {"inherit": "Theo cấu hình hiện tại", "review": "Sale duyệt", "pilot": "Tự động có điều kiện"}


def _key(account_id):
    return "inbox_v5_" + sha256(account_id.encode()).hexdigest()[:40]


def _mode(flag):
    if flag is None:
        return "inherit"
    mode = flag.value.partition(":")[0]
    return mode if mode in MODES else "review"


def mode_for(db, account_id):
    return _mode(db.get(SystemFlag, _key(account_id), populate_existing=True))


def configure(db, account_id, mode, expected):
    """Serialize with dispatch's Account lock, including on SQLite. Caller commits."""
    if mode not in MODES:
        raise ValueError("Chế độ không hợp lệ.")
    if not db.query(Account).filter(Account.id == account_id).update(
        {Account.id: Account.id}, synchronize_session=False
    ):
        raise ValueError("Không tìm thấy tài khoản.")
    key = _key(account_id)
    flag = db.get(SystemFlag, key, populate_existing=True)
    if expected != (flag.value if flag else "default"):
        raise ValueError("Cấu hình vừa thay đổi. Vui lòng xem lại trước khi lưu.")
    before = _mode(flag)
    if mode == before and (not flag or flag.value.startswith(mode + ":")):
        return False
    if flag is None:
        flag = SystemFlag(key=key)
        db.add(flag)
    flag.value = mode + ":" + uuid4().hex
    flag.updated_at = utcnow()
    db.add(AuditLog(actor="admin", action="INBOX_V5_MODE", account_id=account_id, result=mode,
                    details_json=json.dumps({"before": before, "after": mode})))
    db.flush()
    return True


def panel(db):
    from app.core.engine import is_stop_all_enabled

    flags = {f.key: f for f in db.query(SystemFlag).filter(SystemFlag.key.startswith("inbox_v5_"))}
    rows = []
    for acc in db.query(Account).order_by(Account.name, Account.id):
        flag = flags.get(_key(acc.id))
        rows.append(dict(account=acc, mode=_mode(flag), expected=flag.value if flag else "default"))
    return dict(rows=rows, modes=MODES, stopped=is_stop_all_enabled(db))


def _utc(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def dispatch_block(db, task, conv):
    """Recheck after generation under dispatch locks. The live catalog validator still runs next."""
    from app.autosale.inbox_pro import customer_opted_out, is_conversation_human_yielding

    flag = db.get(SystemFlag, _key(task.account_id), populate_existing=True)
    mode = _mode(flag)
    if flag and (not task.created_at or _utc(task.created_at) <= _utc(flag.updated_at)):
        return "INBOX_V5_CHANGED"
    if mode == "review":
        return "INBOX_V5_REVIEW"
    followup = (task.idempotency_key or "").startswith("followup:")
    care = (task.idempotency_key or "").startswith("care:")
    if (followup or care) and conv is None:
        return "INBOX_V5_CONTEXT"
    if conv is None or conv.account_id != task.account_id:
        return "INBOX_V5_CONTEXT" if mode == "pilot" or conv else None
    if customer_opted_out(db, conv.id):
        return "INBOX_V5_STOP"
    if is_conversation_human_yielding(db, conv.id):
        return "INBOX_V5_HUMAN_YIELD"
    try:
        data = json.loads(task.payload_json or "{}")
    except ValueError:
        return "INBOX_V5_INVALID"
    if not isinstance(data, dict):
        return "INBOX_V5_INVALID"
    if data.get("external_thread_id") and data["external_thread_id"] != conv.external_thread_id:
        return "INBOX_V5_CONTEXT"
    if followup or care:
        from app.autosale.advisor_memory import recall
        from app.core.models import FollowUpSchedule, PostPurchaseCareSchedule

        if mode == "pilot" or (followup and conv.lead_outcome in {"WON", "LOST"}):
            return "INBOX_V5_FOLLOWUP"
        schedule = db.get(FollowUpSchedule if followup else PostPurchaseCareSchedule,
                          task.idempotency_key.partition(":")[2], populate_existing=True)
        if (not schedule or schedule.status != "QUEUED" or schedule.conversation_id != conv.id
                or schedule.account_id != task.account_id or data.get("external_thread_id") != conv.external_thread_id):
            return "INBOX_V5_FOLLOWUP"
        if recall(db, conv.id).get("opt_out"):
            return "INBOX_V5_STOP"
    if mode == "inherit":
        return None
    if (conv.lead_outcome or "OPEN") not in {"OPEN", "QUALIFIED"} or None in (
        task.expected_context_v, task.expected_handoff_v, task.expected_policy_v
    ):
        return "INBOX_V5_CONTEXT"
    latest = db.query(Message).filter_by(conversation_id=conv.id, account_id=task.account_id).order_by(
        Message.created_at.desc(), Message.id.desc()).first()
    try:
        if not latest or latest.sender_origin != "CUSTOMER" or not latest.content_text or not data["text"].strip():
            return "INBOX_V5_CONTEXT"
        last_text = latest.content_text.strip()
        combined = data["customer_text"].strip()
        mid = data.get("last_customer_message_id")
        if mid is not None and mid != latest.id:
            return "INBOX_V5_CONTEXT"
        if combined != last_text and not (mid == latest.id and combined.endswith("\n" + last_text)):
            return "INBOX_V5_CONTEXT"
        snapshot = json.loads(task.catalog_snapshot_json or "{}")
        skus = json.loads(task.referenced_skus_json or "[]")
        if not isinstance(skus, list) or not skus or set(skus) != set(snapshot):
            return "INBOX_V5_STOCK"
        items = [snapshot[s] for s in skus]
        if any(snapshot[s]["sku"] != s for s in skus):
            return "INBOX_V5_STOCK"
        if any(item["status"] != "CON_HANG" for item in items):
            return "INBOX_V5_STOCK"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "INBOX_V5_INVALID"
    return None
