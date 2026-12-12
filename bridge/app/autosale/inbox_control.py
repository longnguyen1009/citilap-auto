"""Per-account restrictions, independent of the existing account and conversation permissions."""
import json
from datetime import UTC
from hashlib import sha256
from uuid import uuid4

from app.brain.sales_brain import plan, review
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


def eligible(guidance, quality, items):
    allowed = {row["sku"] for row in guidance["shortlist"]}
    return (
        quality["route"] == "auto" and quality["score"] >= 95
        and guidance["intent_hint"] in {"price", "stock", "consult", "compare"}
        and bool(items)
        and all(it["status"] == "CON_HANG" and it["sku"] in allowed for it in items)
    )


def restrict_reply(mode, guidance, quality, items, outcome):
    if mode == "inherit" or quality["route"] != "auto":
        return
    if mode == "pilot" and outcome in {"OPEN", "QUALIFIED"} and eligible(guidance, quality, items):
        return
    quality["route"] = "draft"
    note = "Sale duyệt" if mode == "review" else "Chưa đủ điều kiện tự gửi"
    quality["summary"] = note + " · " + quality["summary"]


def _utc(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def dispatch_block(db, task, conv):
    """Recheck after generation under dispatch locks. The live catalog validator still runs next."""
    from app.autosale.advisor_memory import recall

    flag = db.get(SystemFlag, _key(task.account_id), populate_existing=True)
    mode = _mode(flag)
    if flag and (not task.created_at or _utc(task.created_at) <= _utc(flag.updated_at)):
        return "INBOX_V5_CHANGED"
    if mode == "review":
        return "INBOX_V5_REVIEW"
    if conv is None or conv.account_id != task.account_id:
        return "INBOX_V5_CONTEXT" if mode == "pilot" or conv else None
    followup = (task.idempotency_key or "").startswith("followup:")
    if followup and (mode == "pilot" or conv.lead_outcome in {"WON", "LOST"}):
        return "INBOX_V5_FOLLOWUP"
    if mode == "inherit" and not followup:
        return None
    facts = recall(db, conv.id)
    if facts.get("opt_out"):
        return "INBOX_V5_STOP"
    if mode == "inherit":
        return None
    if (conv.lead_outcome or "OPEN") not in {"OPEN", "QUALIFIED"} or None in (
        task.expected_context_v, task.expected_handoff_v, task.expected_policy_v
    ):
        return "INBOX_V5_CONTEXT"
    latest = db.query(Message).filter(Message.conversation_id == conv.id).order_by(
        Message.created_at.desc(), Message.id.desc()).first()
    try:
        data = json.loads(task.payload_json)
        if (not latest or latest.sender_origin != "CUSTOMER" or not latest.content_text
                or latest.content_text.strip() != data["customer_text"].strip() or not data["text"].strip()):
            return "INBOX_V5_CONTEXT"
        snapshot = json.loads(task.catalog_snapshot_json or "{}")
        skus = json.loads(task.referenced_skus_json or "[]")
        if not isinstance(skus, list) or not skus or set(skus) != set(snapshot):
            return "INBOX_V5_STOCK"
        items = [snapshot[s] for s in skus]
        if any(snapshot[s]["sku"] != s for s in skus):
            return "INBOX_V5_STOCK"
        stock = [dict(it, model=it["model_name"], specs=it["specs_summary"]) for it in items]
        guidance = plan(facts, latest.content_text, stock, conv.lead_outcome)
        if not eligible(guidance, review(guidance, data["text"], items), items):
            return "INBOX_V5_QUALITY"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "INBOX_V5_INVALID"
    return None
