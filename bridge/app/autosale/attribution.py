"""Evidence-backed Attribution Code tracking (R3C2): idempotent customer mentions & WON orders."""
from __future__ import annotations

import hashlib
import re
from typing import Any, cast

from sqlalchemy import delete, func, inspect, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.core.models import (
    AttributionCode,
    AttributionMention,
    AttributionWonOrder,
    Conversation,
    utcnow,
)


def _has_attribution_evidence_tables(session: Session) -> bool:
    """Check auxiliary evidence tables on the active connection (never swallows introspection errors)."""
    insp = inspect(session.connection())
    return bool(
        insp.has_table(AttributionCode.__tablename__)
        and insp.has_table(AttributionMention.__tablename__)
        and insp.has_table(AttributionWonOrder.__tablename__)
    )


def _extract_group_id_from_source_tag(source_tag: str | None) -> str | None:
    if not source_tag or not source_tag.startswith("src:group:"):
        return None
    gid = source_tag[len("src:group:") :].split(":", 1)[0].strip()
    return gid or None


def _matches_full_token(text: str, code: str) -> bool:
    """Match `code` strictly as a standalone token (never as a substring of another token)."""
    if not text or not code:
        return False
    pattern = rf"(?<![A-Za-z0-9_-]){re.escape(code)}(?![A-Za-z0-9_-])"
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


def _is_code_in_scope(
    ac: AttributionCode,
    *,
    account_id: str,
    conv_group_id: str | None,
) -> bool:
    if not ac.is_active:
        return False
    if ac.account_id and ac.account_id.strip() and ac.account_id.strip() != account_id:
        return False
    if ac.group_id and ac.group_id.strip():
        if conv_group_id is not None and conv_group_id != ac.group_id.strip():
            return False
    return True


def _lock_codes_for_update(session: Session, codes: set[str]) -> list[AttributionCode]:
    """
    Acquire row locks on `AttributionCode` rows in deterministic sorted order (`ORDER BY code`)
    BEFORE inserting/deleting evidence or recomputing counts.
    - PostgreSQL: `SELECT ... ORDER BY code FOR UPDATE` serializes concurrent READ COMMITTED sessions.
    - SQLite: native no-op `UPDATE attribution_codes SET code = code WHERE code IN (...)` acquires
      the RESERVED write lock before reading owner/counts so concurrent reversals serialize cleanly.
    """
    if not codes:
        return []
    ordered = sorted(codes)
    if session.get_bind().dialect.name == "sqlite":
        session.execute(
            update(AttributionCode)
            .where(AttributionCode.code.in_(ordered))
            .values(code=AttributionCode.code)
            .execution_options(synchronize_session=False)
        )
    return list(
        session.execute(
            select(AttributionCode)
            .where(AttributionCode.code.in_(ordered))
            .order_by(AttributionCode.code.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )


def _sync_code_counters(session: Session, codes: set[str]) -> None:
    """Recompute mentions_count & won_orders_count from evidence tables while holding sorted code locks."""
    for code in sorted(codes):
        m_count = int(
            session.execute(
                select(func.count(AttributionMention.id)).where(AttributionMention.code == code)
            ).scalar_one()
            or 0
        )
        w_count = int(
            session.execute(
                select(func.count(AttributionWonOrder.id)).where(AttributionWonOrder.code == code)
            ).scalar_one()
            or 0
        )
        session.execute(
            update(AttributionCode)
            .where(AttributionCode.code == code)
            .values(mentions_count=m_count, won_orders_count=w_count)
            .execution_options(synchronize_session=False)
        )


def _insert_ignore(session: Session, model_cls: type[Any], values: dict[str, Any]) -> int:
    dialect_name = session.get_bind().dialect.name
    stmt: Any
    if dialect_name == "postgresql":
        stmt = pg_insert(model_cls).values(**values).on_conflict_do_nothing(index_elements=["id"])
    elif dialect_name == "sqlite":
        stmt = sqlite_insert(model_cls).values(**values).on_conflict_do_nothing(index_elements=["id"])
    else:
        raise NotImplementedError(f"Unsupported dialect for idempotent attribution insert: {dialect_name}")
    res = cast(CursorResult[Any], session.execute(stmt))
    return int(res.rowcount or 0)


def record_customer_attribution_mentions(
    session: Session,
    *,
    conversation: Conversation,
    message_id: str,
    external_msg_id: str,
    content_text: str,
    commit: bool = False,
) -> list[str]:
    """
    Detect active in-scope AttributionCodes in a verified CUSTOMER inbound message and persist
    idempotent evidence rows in `attribution_mentions` (never overwrites verified `source_tag`,
    never counts outgoing/AI/duplicate messages). Acquires sorted `AttributionCode` row locks
    before inserting evidence and recomputing counts so concurrent PG sessions never lose updates.
    """
    if not content_text or not content_text.strip():
        return []
    if not _has_attribution_evidence_tables(session):
        return []

    active_codes = (
        session.execute(
            select(AttributionCode).where(AttributionCode.is_active.is_(True))
        )
        .scalars()
        .all()
    )
    if not active_codes:
        return []

    conv_group_id = _extract_group_id_from_source_tag(conversation.source_tag)
    candidate_code_names = {
        ac.code
        for ac in active_codes
        if _is_code_in_scope(ac, account_id=conversation.account_id, conv_group_id=conv_group_id)
        and _matches_full_token(content_text, ac.code)
    }
    if not candidate_code_names:
        return []

    # Acquire sorted row locks on matched codes BEFORE evidence write & COUNT(*) -> UPDATE
    locked_rows = _lock_codes_for_update(session, candidate_code_names)
    now = utcnow()
    matched_codes: list[str] = []
    affected_codes: set[str] = set()

    for ac in locked_rows:
        # Re-verify scope/active state after acquiring lock
        if not _is_code_in_scope(ac, account_id=conversation.account_id, conv_group_id=conv_group_id):
            continue

        evidence_key = f"{ac.code}|{conversation.channel_type}|{conversation.account_id}|{external_msg_id}"
        mention_id = f"am_{hashlib.sha256(evidence_key.encode('utf-8')).hexdigest()[:24]}"
        inserted = _insert_ignore(
            session,
            AttributionMention,
            {
                "id": mention_id,
                "code": ac.code,
                "conversation_id": conversation.id,
                "message_id": message_id,
                "account_id": conversation.account_id,
                "created_at": now,
            },
        )
        if inserted == 1:
            matched_codes.append(ac.code)
        affected_codes.add(ac.code)

    if affected_codes:
        _sync_code_counters(session, affected_codes)
        if commit:
            session.commit()
    return matched_codes


def _release_or_reassign_won_row(
    session: Session,
    old_row: AttributionWonOrder,
    *,
    releasing_conv_id: str,
) -> None:
    """
    When a conversation stops backing `old_row` (outcome reversed OR order_code changed),
    preserve the order row by reassigning `conversation_id` if another still-WON conversation
    mentions the same code and shares the same `order_code`; otherwise delete it.
    """
    if old_row.order_code:
        other_won = (
            session.execute(
                select(Conversation.id)
                .join(
                    AttributionMention,
                    AttributionMention.conversation_id == Conversation.id,
                )
                .where(
                    Conversation.id != releasing_conv_id,
                    Conversation.lead_outcome == "WON",
                    func.upper(func.trim(Conversation.order_code)) == old_row.order_code,
                    AttributionMention.code == old_row.code,
                )
                .limit(1)
            )
            .scalar_one_or_none()
        )
        if other_won is not None:
            session.execute(
                update(AttributionWonOrder)
                .where(AttributionWonOrder.id == old_row.id)
                .values(conversation_id=other_won)
                .execution_options(synchronize_session=False)
            )
            return
    session.execute(delete(AttributionWonOrder).where(AttributionWonOrder.id == old_row.id))


def sync_conversation_won_attribution(
    session: Session,
    *,
    conversation: Conversation,
    outcome: str,
    order_code: str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """
    Keep `attribution_won_orders` and `AttributionCode.won_orders_count` idempotently synchronized
    when a conversation's sales outcome is set or changed (`WON` / `LOST` / `QUALIFIED`).
    Acquires sorted `AttributionCode` row locks before mutating evidence and recounting.
    - Deduplicates by normalized `order_code` when present (two conversations sharing the same
      `order_code` count as 1 WON order), falling back to `conversation.id` when absent.
    - Changing `WON -> LOST/QUALIFIED` removes evidence owned by this conversation unless another
      still-`WON` conversation backs the same `order_code`.
    """
    if not _has_attribution_evidence_tables(session):
        return {"updated_codes": []}

    mentioned_codes = set(
        session.execute(
            select(AttributionMention.code)
            .where(AttributionMention.conversation_id == conversation.id)
            .distinct()
        )
        .scalars()
        .all()
    )
    probe_won_codes = set(
        session.execute(
            select(AttributionWonOrder.code)
            .where(AttributionWonOrder.conversation_id == conversation.id)
            .distinct()
        )
        .scalars()
        .all()
    )
    affected_codes: set[str] = mentioned_codes | probe_won_codes
    if not affected_codes:
        return {"updated_codes": []}

    # Serialize concurrent WON/LOST updates per code in deterministic sorted order
    _lock_codes_for_update(session, affected_codes)

    # Re-read existing WON rows fresh after acquiring sorted code locks
    existing_won_rows = (
        session.execute(
            select(AttributionWonOrder)
            .where(AttributionWonOrder.conversation_id == conversation.id)
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    affected_codes |= {r.code for r in existing_won_rows}

    now = utcnow()
    clean_order = (order_code or "").strip().upper() or None

    if outcome == "WON":
        order_key = f"order:{clean_order}" if clean_order else f"conv:{conversation.id}"
        for old_row in existing_won_rows:
            if old_row.order_key != order_key:
                _release_or_reassign_won_row(session, old_row, releasing_conv_id=conversation.id)

        for code in sorted(mentioned_codes):
            aw_id = f"aw_{hashlib.sha256(f'{code}|{order_key}'.encode('utf-8')).hexdigest()[:24]}"
            _insert_ignore(
                session,
                AttributionWonOrder,
                {
                    "id": aw_id,
                    "code": code,
                    "order_key": order_key,
                    "conversation_id": conversation.id,
                    "order_code": clean_order,
                    "created_at": now,
                },
            )
    else:
        for old_row in existing_won_rows:
            _release_or_reassign_won_row(session, old_row, releasing_conv_id=conversation.id)

    _sync_code_counters(session, affected_codes)
    if commit:
        session.commit()
    return {"updated_codes": sorted(affected_codes)}
