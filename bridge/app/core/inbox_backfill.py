"""Offline connection-scoped read-only inventory and bounded resumable metadata backfill (P0.4D).

Design invariants:
- Read-only inventory runs under ``db.no_autoflush`` and performs zero DB writes or external I/O.
- Backfill defaults to ``dry_run=True`` (zero DB writes) and requires an injected synthetic/provider
  page source; it never invokes live network calls, connectors, or external file fetches.
- Write mode (``dry_run=False``) requires a clean dedicated session (no pending, dirty, deleted,
  flushed-uncommitted, or nested caller transaction state) and never commits or rolls back
  unrelated caller work even on ``should_stop`` or mid-page failure.
- Connection ownership ``(connection_id, account_id, connector_type)`` is pinned as scalars and
  re-verified freshly from DB alongside the scoped ``SyncCheckpoint`` before every write.
- Backfill repairs only existing connection-owned group context and album metadata; it never
  creates messages/conversations, never touches unread/read markers, AI state/history, tasks,
  dispatches, drafts, or CRM aliases, and never revives recalled messages.
"""
from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.message_parity import _normalize_media_metadata, is_recalled_message_meta
from app.core.message_semantics import (
    is_generated_zalo_placeholder_name,
    native_group_auto_copied_name,
    native_group_avatar,
    native_group_count,
    native_group_title,
    safe_group_avatar,
    upsert_conversation_context,
)
from app.core.models import (
    Account,
    Conversation,
    ConversationContext,
    ExternalConnection,
    MediaAsset,
    Message,
    MessageContent,
    SyncCheckpoint,
    utcnow,
)

_MAX_PAGE_SIZE = 200
_MAX_PAGES = 500
_MAX_ITEMS = 5000
_MAX_INVENTORY_MESSAGES = 50000
_VALID_SCOPES = frozenset({"all", "groups", "albums"})
_CHECKPOINT_SOURCE_TYPE = "p04d_meta_backfill"
_INVALID_SENDER_IDS = frozenset({"", "0", "-1", "unknown", "null"})
_SAFE_ASSET_ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
_DESK_MEDIA_BYTES_RE = re.compile(r"\A/api/desk/v1/media/([^/?#]+)/bytes(?:\?.*)?\Z")
_MEDIA_FILES_RE = re.compile(r"\A/api/media/files/([^/?#]+)(?:\?.*)?\Z")
_INBOUND_MEDIA_RE = re.compile(r"\A/api/(?:desk/v1/)?media/inbound/([^/?#]+)(?:\?.*)?\Z")


class BackfillScopeError(ValueError):
    """Raised when a connection, session, checkpoint, or argument fails ownership or bounds validation."""


@dataclass(frozen=True)
class BackfillPage:
    """One bounded page returned by an injected synthetic or offline page source."""

    items: Sequence[Mapping[str, Any]]
    next_cursor: str | None = None
    has_more: bool = False


PageSourceFn = Callable[[str | None, int], BackfillPage | Mapping[str, Any]]


@dataclass
class InventoryReport:
    """Connection-scoped, PII-free read-only inventory counters."""

    connection_id: str
    account_id: str
    connector_type: str
    conversations_scanned: int = 0
    conversations_truncated: bool = False
    messages_scanned: int = 0
    messages_truncated: bool = False
    generated_placeholder_titles: int = 0
    groups_total: int = 0
    groups_missing_official_count: int = 0
    groups_missing_source_title: int = 0
    groups_missing_avatar: int = 0
    album_messages_scanned: int = 0
    album_slots_missing_or_invalid: int = 0
    media_files_known_missing: int = 0
    media_files_unknown_status: int = 0
    duplicate_source_ids: int = 0
    foreign_account_message_rows: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "account_id": self.account_id,
            "connector_type": self.connector_type,
            "conversations_scanned": self.conversations_scanned,
            "conversations_truncated": self.conversations_truncated,
            "messages_scanned": self.messages_scanned,
            "messages_truncated": self.messages_truncated,
            "generated_placeholder_titles": self.generated_placeholder_titles,
            "groups_total": self.groups_total,
            "groups_missing_official_count": self.groups_missing_official_count,
            "groups_missing_source_title": self.groups_missing_source_title,
            "groups_missing_avatar": self.groups_missing_avatar,
            "album_messages_scanned": self.album_messages_scanned,
            "album_slots_missing_or_invalid": self.album_slots_missing_or_invalid,
            "media_files_known_missing": self.media_files_known_missing,
            "media_files_unknown_status": self.media_files_unknown_status,
            "duplicate_source_ids": self.duplicate_source_ids,
            "foreign_account_message_rows": self.foreign_account_message_rows,
        }


@dataclass
class BackfillReport:
    """Outcome summary of one bounded backfill run (PII-free)."""

    connection_id: str
    account_id: str
    scope: str
    dry_run: bool
    checkpoint_id: str
    status: str  # COMPLETED | STOPPED | LIMIT_REACHED | DRY_RUN
    start_cursor: str | None = None
    next_cursor: str | None = None
    has_more: bool = False
    pages_fetched: int = 0
    items_processed: int = 0
    groups_updated: int = 0
    groups_unchanged: int = 0
    albums_updated: int = 0
    albums_unchanged: int = 0
    skipped_recalled: int = 0
    skipped_stale: int = 0
    rejected_count: int = 0
    rejection_reasons: dict[str, int] = field(default_factory=dict)

    def record_rejection(self, reason: str) -> None:
        self.rejected_count += 1
        self.rejection_reasons[reason] = self.rejection_reasons.get(reason, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "account_id": self.account_id,
            "scope": self.scope,
            "dry_run": self.dry_run,
            "checkpoint_id": self.checkpoint_id,
            "status": self.status,
            "start_cursor": self.start_cursor,
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
            "pages_fetched": self.pages_fetched,
            "items_processed": self.items_processed,
            "groups_updated": self.groups_updated,
            "groups_unchanged": self.groups_unchanged,
            "albums_updated": self.albums_updated,
            "albums_unchanged": self.albums_unchanged,
            "skipped_recalled": self.skipped_recalled,
            "skipped_stale": self.skipped_stale,
            "rejected_count": self.rejected_count,
            "rejection_reasons": dict(self.rejection_reasons),
        }


def _safe_json_obj(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _safe_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _require_int_in_range(val: Any, lo: int, hi: int, err_code: str) -> int:
    if type(val) is not int or not (lo <= val <= hi):
        raise BackfillScopeError(err_code)
    return val


def _sqlite_dbapi_has_uncommitted_writes(db: Session) -> bool:
    """Return True if any active SQLite DBAPI connection on ``db`` has uncommitted DML writes."""
    tx = db.get_transaction()
    conns = getattr(tx, "_connections", None) if tx is not None else None
    if not conns:
        return True
    for entry in conns.values():
        sa_conn = entry[0] if isinstance(entry, tuple) and entry else None
        raw = getattr(sa_conn, "connection", None)
        dbapi_conn = getattr(raw, "dbapi_connection", None)
        in_tx = getattr(dbapi_conn, "in_transaction", None)
        if in_tx is not False:
            return True
    return False


def _assert_clean_session_for_write(db: Session) -> None:
    """Reject any caller session with pending, dirty, deleted, or uncommitted write transaction state."""
    if db.new or db.dirty or db.deleted or db.in_nested_transaction():
        raise BackfillScopeError("DIRTY_CALLER_SESSION")
    bind = db.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if db.in_transaction():
        if dialect_name != "sqlite" or _sqlite_dbapi_has_uncommitted_writes(db):
            raise BackfillScopeError("DIRTY_CALLER_SESSION")
    bind_in_tx = getattr(bind, "in_transaction", None)
    if callable(bind_in_tx) and bind_in_tx():
        raw = getattr(bind, "connection", None)
        dbapi_conn = getattr(raw, "dbapi_connection", None)
        if dialect_name != "sqlite" or getattr(dbapi_conn, "in_transaction", None) is not False:
            raise BackfillScopeError("DIRTY_CALLER_SESSION")


def _end_readonly_tx_if_we_started_it(db: Session, *, was_in_tx: bool) -> None:
    """Close our own read-only SQLAlchemy transaction without touching any caller transaction."""
    if not was_in_tx and not db.new and not db.dirty and not db.deleted and db.in_transaction():
        db.rollback()


def _resolve_verified_connection(db: Session, connection_id: str) -> tuple[str, str, str]:
    """Resolve and return pinned scalar ``(connection_id, account_id, connector_type)``."""
    if not isinstance(connection_id, str):
        raise BackfillScopeError("INVALID_CONNECTION_ID")
    clean_id = connection_id.strip()
    if not clean_id or len(clean_id) > 64:
        raise BackfillScopeError("INVALID_CONNECTION_ID")
    conn = db.get(ExternalConnection, clean_id)
    if conn is None:
        raise BackfillScopeError("CONNECTION_NOT_FOUND")
    if not conn.account_id or not conn.account_id.strip():
        raise BackfillScopeError("CONNECTION_UNBOUND_ACCOUNT")
    acc = db.get(Account, conn.account_id)
    if acc is None:
        raise BackfillScopeError("ACCOUNT_NOT_FOUND")
    return str(conn.id), str(conn.account_id), str(conn.connector_type)


def _thread_prefix_for_parts(connector_type: str, connection_id: str) -> str:
    if connector_type in ("zalo_ctdozlite", "zalo_personal"):
        return f"zalo:{connection_id}:"
    return f"{connector_type}:{connection_id}:"


def _extract_exact_native_tid(external_thread_id: str | None, prefix: str) -> str | None:
    """Return exact case-sensitive native thread ID only when owned by ``prefix`` without colon collision."""
    if not external_thread_id or not external_thread_id.startswith(prefix):
        return None
    tid = external_thread_id[len(prefix) :]
    if not tid or ":" in tid or tid != tid.strip():
        return None
    return tid


def _checkpoint_id_for(connection_id: str, scope: str) -> str:
    cid = f"p04d_backfill:{connection_id}:{scope}"
    if len(cid) > 128:
        raise BackfillScopeError("CHECKPOINT_ID_TOO_LONG")
    return cid


def _checkpoint_target_for(connection_id: str, account_id: str) -> str:
    return f"{connection_id}:{account_id}"


def _clean_positive_int(val: Any) -> int | None:
    if type(val) is int and 0 < val <= 2**31 - 1:
        return val
    return None


def _clean_nonneg_int(val: Any) -> int | None:
    if type(val) is int and 0 <= val <= 2**62:
        return val
    return None


def _dt_to_epoch_ms(dt: datetime | None) -> int | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _extract_group_existing_obs_ms(ctx: ConversationContext | None, ev: Mapping[str, Any]) -> int | None:
    candidates: list[int] = []
    for key in ("backfillObservedAtMs", "observedAtMs", "updatedAtMs", "lastSyncedAtMs"):
        v = _clean_nonneg_int(ev.get(key))
        if v is not None:
            candidates.append(v)
    if ctx is not None:
        dt_ms = _dt_to_epoch_ms(ctx.updated_at)
        if dt_ms is not None:
            candidates.append(dt_ms)
    return max(candidates) if candidates else None


def _extract_album_existing_obs_ms(
    msg: Message,
    info: Mapping[str, Any],
    *,
    has_existing_layout: bool,
) -> int | None:
    candidates: list[int] = []
    for key in ("backfill_album_observed_at_ms", "observed_at_ms", "observedAtMs"):
        v = _clean_nonneg_int(info.get(key))
        if v is not None:
            candidates.append(v)
    if has_existing_layout:
        dt_ms = _dt_to_epoch_ms(msg.created_at)
        if dt_ms is not None:
            candidates.append(dt_ms)
    return max(candidates) if candidates else None


def _is_valid_sender_id(val: Any) -> str | None:
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return None
    s = str(val).strip()
    if not s or len(s) > 128 or s.lower() in _INVALID_SENDER_IDS:
        return None
    return s


def _verify_pinned_binding_and_checkpoint(
    db: Session,
    *,
    pinned_conn_id: str,
    pinned_account_id: str,
    pinned_connector_type: str,
    cp_id: str,
    expected_target: str,
) -> SyncCheckpoint | None:
    """Re-read fresh connection binding and checkpoint scope from DB via scalar queries; fail closed on drift."""
    conn_row = (
        db.query(ExternalConnection.account_id, ExternalConnection.connector_type)
        .filter(ExternalConnection.id == pinned_conn_id)
        .first()
    )
    if (
        conn_row is None
        or conn_row[0] != pinned_account_id
        or conn_row[1] != pinned_connector_type
    ):
        raise BackfillScopeError("CONNECTION_BINDING_CHANGED")
    acc_row = db.query(Account.id).filter(Account.id == pinned_account_id).first()
    if acc_row is None:
        raise BackfillScopeError("CONNECTION_BINDING_CHANGED")
    cp_target_row = (
        db.query(SyncCheckpoint.target_id).filter(SyncCheckpoint.id == cp_id).first()
    )
    if cp_target_row is not None and cp_target_row[0] != expected_target:
        raise BackfillScopeError("CHECKPOINT_SCOPE_MISMATCH")
    return db.get(SyncCheckpoint, cp_id) if cp_target_row is not None else None


def _parse_asset_id_from_url(url: str) -> str | None:
    m = _MEDIA_FILES_RE.match(url) or _DESK_MEDIA_BYTES_RE.match(url)
    if not m:
        return None
    asset_id = m.group(1).strip()
    if not asset_id or not _SAFE_ASSET_ID_RE.fullmatch(asset_id) or ".." in asset_id:
        return ""
    return asset_id


def _parse_inbound_file_from_url(url: str) -> str | None:
    m = _INBOUND_MEDIA_RE.match(url)
    if not m:
        return None
    return m.group(1).strip()


def inventory_connection_inbox_metadata(
    db: Session,
    connection_id: str,
    *,
    batch_size: int = 100,
    max_conversations: int = 500,
    max_messages: int = 5000,
    media_root: Path | None = None,
    local_file_exists: Callable[[str], bool] | None = None,
) -> InventoryReport:
    """Read-only, bounded, connection-scoped metadata inventory with zero DB writes or autoflush."""
    _require_int_in_range(batch_size, 1, _MAX_PAGE_SIZE, "INVALID_BATCH_SIZE")
    _require_int_in_range(max_conversations, 1, _MAX_ITEMS, "INVALID_MAX_CONVERSATIONS")
    _require_int_in_range(max_messages, 1, _MAX_INVENTORY_MESSAGES, "INVALID_MAX_MESSAGES")

    was_in_tx = db.in_transaction()
    try:
        with db.no_autoflush:
            pinned_conn_id, pinned_account_id, pinned_connector_type = _resolve_verified_connection(
                db, connection_id
            )
            report = InventoryReport(
                connection_id=pinned_conn_id,
                account_id=pinned_account_id,
                connector_type=pinned_connector_type,
            )
            prefix = _thread_prefix_for_parts(pinned_connector_type, pinned_conn_id)
            esc_prefix = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_pat = esc_prefix + "%"
            colon_exclude_pat = esc_prefix + "%:%"

            # Bounded keyset pagination over connection-owned conversations (exact case + no colon collision).
            # Also bound raw candidate rows inspected to prevent unbounded scans under case-colliding siblings.
            max_raw_conv_rows = max_conversations * 4
            raw_conv_rows_inspected = 0
            last_conv_id = ""
            scoped_convs: list[tuple[Conversation, str]] = []
            while len(scoped_convs) < max_conversations and raw_conv_rows_inspected < max_raw_conv_rows:
                remaining_raw = max_raw_conv_rows - raw_conv_rows_inspected
                take = min(batch_size, remaining_raw)
                q = db.query(Conversation).filter(
                    Conversation.account_id == pinned_account_id,
                    Conversation.external_thread_id.like(like_pat, escape="\\"),
                    Conversation.external_thread_id.not_like(colon_exclude_pat, escape="\\"),
                )
                if last_conv_id:
                    q = q.filter(Conversation.id > last_conv_id)
                rows = q.order_by(Conversation.id.asc()).limit(take + 1).all()
                if not rows:
                    break
                has_more_raw = len(rows) > take
                page_rows = rows[:take]
                raw_conv_rows_inspected += len(page_rows)
                last_conv_id = page_rows[-1].id

                for row_idx, conv in enumerate(page_rows):
                    tid = _extract_exact_native_tid(conv.external_thread_id, prefix)
                    if tid is None:
                        continue
                    if len(scoped_convs) >= max_conversations:
                        report.conversations_truncated = True
                        break
                    scoped_convs.append((conv, tid))
                    if len(scoped_convs) == max_conversations:
                        # Check if any owned row remains in the rest of this page or DB.
                        rest_has_owned = any(
                            _extract_exact_native_tid(c.external_thread_id, prefix) is not None
                            for c in page_rows[row_idx + 1 :]
                        )
                        if rest_has_owned or has_more_raw:
                            report.conversations_truncated = True
                        break

                if report.conversations_truncated or not has_more_raw:
                    break
                if raw_conv_rows_inspected >= max_raw_conv_rows and has_more_raw:
                    report.conversations_truncated = True
                    break

            report.conversations_scanned = len(scoped_convs)
            if not scoped_convs:
                return report

            conv_ids = [c.id for c, _ in scoped_convs]
            ctx_map: dict[str, ConversationContext] = {}
            for i in range(0, len(conv_ids), batch_size):
                chunk = conv_ids[i : i + batch_size]
                for ctx in (
                    db.query(ConversationContext)
                    .filter(ConversationContext.conversation_id.in_(chunk))
                    .all()
                ):
                    ctx_map[ctx.conversation_id] = ctx

            # Conversation & group metadata inventory
            for conv, tid in scoped_convs:
                ctx = ctx_map.get(conv.id)
                is_group = bool(ctx is not None and ctx.peer_kind == "GROUP")
                if is_generated_zalo_placeholder_name(conv.customer_name, tid, is_group=is_group) or (
                    ctx is not None
                    and is_generated_zalo_placeholder_name(ctx.display_name, tid, is_group=is_group)
                ):
                    report.generated_placeholder_titles += 1
                if is_group:
                    report.groups_total += 1
                    if native_group_count(ctx) is None:
                        report.groups_missing_official_count += 1
                    if not native_group_title(ctx):
                        report.groups_missing_source_title += 1
                    if not native_group_avatar(ctx):
                        report.groups_missing_avatar += 1

            # Bounded message & media/album inventory per scoped conversation (no external I/O)
            asset_exists_cache: dict[str, bool] = {}

            def _check_media_asset_exists(asset_id: str) -> bool:
                if asset_id not in asset_exists_cache:
                    asset_exists_cache[asset_id] = db.get(MediaAsset, asset_id) is not None
                return asset_exists_cache[asset_id]

            def _check_inbound_local_file(file_name: str) -> bool | None:
                if not file_name or "/" in file_name or "\\" in file_name or ".." in file_name:
                    return False
                if local_file_exists is not None:
                    return bool(local_file_exists(file_name))
                if media_root is not None:
                    safe_name = Path(file_name).name
                    if safe_name != file_name:
                        return False
                    return (media_root / safe_name).is_file()
                return None

            # Count BOTH own and foreign rows against total_msg_rows_inspected so foreign rows stay bounded.
            total_msg_rows_inspected = 0

            for conv_idx, (conv, _tid) in enumerate(scoped_convs):
                if total_msg_rows_inspected >= max_messages:
                    remaining_ids = [c.id for c, _ in scoped_convs[conv_idx:]]
                    for i in range(0, len(remaining_ids), batch_size):
                        chunk = remaining_ids[i : i + batch_size]
                        has_any = (
                            db.query(Message.id)
                            .filter(Message.conversation_id.in_(chunk))
                            .limit(1)
                            .first()
                        )
                        if has_any is not None:
                            report.messages_truncated = True
                            break
                    break

                seen_ext_ids: set[str] = set()
                seen_cli_ids: set[str] = set()
                album_slots_by_id: dict[str, tuple[int, list[int]]] = {}
                last_msg_id = ""

                while total_msg_rows_inspected < max_messages:
                    remaining_msgs = max_messages - total_msg_rows_inspected
                    take = min(batch_size, remaining_msgs)
                    mq = db.query(Message).filter(Message.conversation_id == conv.id)
                    if last_msg_id:
                        mq = mq.filter(Message.id > last_msg_id)
                    mrows = mq.order_by(Message.id.asc()).limit(take + 1).all()
                    if not mrows:
                        break
                    has_more_msgs = len(mrows) > take
                    page_msgs = mrows[:take]
                    last_msg_id = page_msgs[-1].id
                    total_msg_rows_inspected += len(page_msgs)

                    own_msgs: list[Message] = []
                    for m in page_msgs:
                        if m.account_id != pinned_account_id:
                            report.foreign_account_message_rows += 1
                            continue
                        own_msgs.append(m)
                    report.messages_scanned += len(own_msgs)

                    if own_msgs:
                        mc_map = {
                            mc.message_id: mc
                            for mc in db.query(MessageContent)
                            .filter(MessageContent.message_id.in_([m.id for m in own_msgs]))
                            .all()
                        }
                        for m in own_msgs:
                            ext_mid = (m.external_msg_id or "").strip()
                            if ext_mid:
                                if ext_mid in seen_ext_ids:
                                    report.duplicate_source_ids += 1
                                else:
                                    seen_ext_ids.add(ext_mid)

                            mc = mc_map.get(m.id)
                            if mc is None:
                                continue
                            info = _safe_json_obj(mc.metadata_json)
                            msg_cli_ids: list[str] = []
                            raw_cli = str(info.get("cli_msg_id") or "").strip()
                            if raw_cli:
                                msg_cli_ids.append(raw_cli)
                            raw_cli_list = info.get("cli_msg_ids")
                            if isinstance(raw_cli_list, list):
                                for item in raw_cli_list:
                                    c_val = str(item or "").strip()
                                    if c_val and c_val not in msg_cli_ids:
                                        msg_cli_ids.append(c_val)
                            if msg_cli_ids:
                                if any(c_val in seen_cli_ids for c_val in msg_cli_ids):
                                    report.duplicate_source_ids += 1
                                seen_cli_ids.update(msg_cli_ids)

                            if is_recalled_message_meta(mc, info):
                                continue

                            # Album slot validation
                            raw_mm = info.get("media_metadata")
                            raw_layout = (
                                raw_mm.get("album_layout")
                                if isinstance(raw_mm, Mapping) and raw_mm.get("album_layout") is not None
                                else (raw_mm.get("media_group") if isinstance(raw_mm, Mapping) else None)
                            )
                            if raw_layout is not None:
                                report.album_messages_scanned += 1
                                norm_mm = _normalize_media_metadata(info, None)
                                norm_layout = (
                                    norm_mm.get("album_layout") if isinstance(norm_mm, Mapping) else None
                                )
                                if not isinstance(norm_layout, Mapping):
                                    report.album_slots_missing_or_invalid += 1
                                else:
                                    aid = str(norm_layout["id"])
                                    slot_idx = int(norm_layout["index"])
                                    slot_total = int(norm_layout["total"])
                                    prev_entry = album_slots_by_id.get(aid)
                                    if prev_entry is None:
                                        album_slots_by_id[aid] = (slot_total, [slot_idx])
                                    else:
                                        prev_total, slots_list = prev_entry
                                        if prev_total != slot_total:
                                            report.album_slots_missing_or_invalid += 1
                                        slots_list.append(slot_idx)

                            # Media file inventory (actual Bridge URL forms, DB metadata only / optional FS check)
                            mirror_status = str(info.get("mirror_status") or "").strip().lower()
                            urls = _safe_json_list(mc.media_urls_json)
                            if mirror_status in ("expired", "unavailable"):
                                report.media_files_known_missing += max(1, len(urls))
                            elif urls:
                                for raw_u in urls:
                                    if not isinstance(raw_u, str) or not raw_u.strip():
                                        continue
                                    u = raw_u.strip()
                                    asset_id = _parse_asset_id_from_url(u)
                                    if asset_id is not None:
                                        if not asset_id or not _check_media_asset_exists(asset_id):
                                            report.media_files_known_missing += 1
                                        continue
                                    fname = _parse_inbound_file_from_url(u)
                                    if fname is not None:
                                        exists = _check_inbound_local_file(fname)
                                        if exists is False:
                                            report.media_files_known_missing += 1
                                        elif exists is None:
                                            report.media_files_unknown_status += 1
                                        continue
                                    report.media_files_unknown_status += 1

                    if total_msg_rows_inspected >= max_messages and has_more_msgs:
                        report.messages_truncated = True
                        break
                    if not has_more_msgs:
                        break

                # Count missing or duplicate slots per album within this conversation
                for expected_total, observed_slots in album_slots_by_id.values():
                    unique_slots = set(observed_slots)
                    dup_slots = len(observed_slots) - len(unique_slots)
                    missing_slots = max(0, expected_total - len(unique_slots))
                    report.album_slots_missing_or_invalid += dup_slots + missing_slots

        return report
    finally:
        _end_readonly_tx_if_we_started_it(db, was_in_tx=was_in_tx)


def _coerce_page(raw: BackfillPage | Mapping[str, Any]) -> BackfillPage:
    """Validate typed ``BackfillPage`` and ``Mapping`` payloads identically before any writes."""
    if isinstance(raw, BackfillPage):
        items = raw.items
        next_cursor = raw.next_cursor
        has_more = raw.has_more
    elif isinstance(raw, Mapping):
        items = raw.get("items")
        next_cursor = raw.get("next_cursor")
        has_more = raw.get("has_more", False)
    else:
        raise BackfillScopeError("INVALID_PAGE_PAYLOAD")

    if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
        raise BackfillScopeError("INVALID_PAGE_ITEMS")
    if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 512):
        raise BackfillScopeError("INVALID_NEXT_CURSOR")
    if not isinstance(has_more, bool):
        raise BackfillScopeError("INVALID_HAS_MORE")
    return BackfillPage(items=items, next_cursor=next_cursor, has_more=has_more)


def _find_owned_conversation(
    db: Session,
    *,
    pinned_account_id: str,
    pinned_prefix: str,
    tid: str,
) -> tuple[Conversation | None, str | None]:
    canonical = f"{pinned_prefix}{tid}"
    matches = (
        db.query(Conversation)
        .filter(
            Conversation.account_id == pinned_account_id,
            Conversation.external_thread_id == canonical,
        )
        .limit(4)
        .all()
    )
    exact = [
        c
        for c in matches
        if c.account_id == pinned_account_id and c.external_thread_id == canonical
    ]
    if not exact:
        return None, "TARGET_NOT_FOUND"
    if len(exact) > 1:
        return None, "AMBIGUOUS_TARGET"
    return exact[0], None


def _apply_group_backfill_item(
    db: Session,
    *,
    pinned_account_id: str,
    pinned_connector_type: str,
    pinned_prefix: str,
    item: Mapping[str, Any],
    dry_run: bool,
) -> str:
    """Apply one authoritative group metadata repair. Returns outcome token."""
    raw_tid = item.get("thread_id") if "thread_id" in item else item.get("threadId")
    if raw_tid is None or isinstance(raw_tid, bool) or not isinstance(raw_tid, (str, int)):
        return "REJECT:INVALID_THREAD_ID"
    tid = str(raw_tid).strip()
    if not tid or len(tid) > 128 or ":" in tid:
        return "REJECT:INVALID_THREAD_ID"

    conv, err = _find_owned_conversation(
        db, pinned_account_id=pinned_account_id, pinned_prefix=pinned_prefix, tid=tid
    )
    if err is not None or conv is None:
        return f"REJECT:{err or 'TARGET_NOT_FOUND'}"

    existing_ctx = db.get(ConversationContext, conv.id)
    if existing_ctx is not None and existing_ctx.peer_kind != "GROUP":
        return "REJECT:NON_GROUP_TARGET"

    raw_obs = item.get("observed_at_ms") if "observed_at_ms" in item else item.get("observedAtMs")
    if raw_obs is not None and _clean_nonneg_int(raw_obs) is None:
        return "REJECT:INVALID_OBSERVED_AT"
    incoming_obs = _clean_nonneg_int(raw_obs)

    existing_ev = _safe_json_obj(existing_ctx.evidence_json if existing_ctx else None)
    existing_obs_ms = _extract_group_existing_obs_ms(existing_ctx, existing_ev)

    raw_title = str(item.get("thread_name") or item.get("threadName") or "").strip()
    valid_title = (
        raw_title[:256]
        if (raw_title and not is_generated_zalo_placeholder_name(raw_title, tid, is_group=True))
        else ""
    )

    raw_count = item.get("member_count") if "member_count" in item else item.get("memberCount")
    if raw_count is not None and _clean_positive_int(raw_count) is None:
        return "REJECT:INVALID_MEMBER_COUNT"
    valid_count = _clean_positive_int(raw_count)

    raw_avatar = item.get("group_avatar") if "group_avatar" in item else item.get("groupAvatar")
    valid_avatar = ""
    if raw_avatar is not None:
        if not isinstance(raw_avatar, str):
            return "REJECT:INVALID_AVATAR"
        checked_av = safe_group_avatar(raw_avatar, allow_reset=True)
        if raw_avatar.strip() and not checked_av:
            return "REJECT:INVALID_AVATAR"
        valid_avatar = checked_av

    if not valid_title and valid_count is None and not valid_avatar:
        return "UNCHANGED"

    expected_provider = "ctdozlite" if pinned_connector_type == "zalo_ctdozlite" else "zalo"
    prev_source_title = (
        (existing_ctx.display_name or "").strip()
        if (existing_ctx is not None and existing_ctx.peer_kind == "GROUP" and existing_ctx.native_thread_id == tid)
        else ""
    )
    prev_title_is_missing = not prev_source_title or is_generated_zalo_placeholder_name(
        prev_source_title, tid, is_group=True
    )
    prev_count = native_group_count(existing_ctx)
    prev_avatar = native_group_avatar(existing_ctx)
    prev_auto_copied = native_group_auto_copied_name(existing_ctx)
    avatar_update = "" if valid_avatar.endswith("/default") else valid_avatar

    # Freshness guard (M4): older or untimestamped items never overwrite fresher live/timestamped values,
    # while still allowing safe repairs of strictly missing fields.
    is_stale = bool(
        existing_obs_ms is not None and (incoming_obs is None or incoming_obs < existing_obs_ms)
    )
    if is_stale:
        eff_title = valid_title if (valid_title and prev_title_is_missing) else ""
        eff_count = valid_count if (valid_count is not None and prev_count is None) else None
        eff_avatar = (
            valid_avatar
            if (valid_avatar and not valid_avatar.endswith("/default") and not prev_avatar)
            else ""
        )
        eff_avatar_update = eff_avatar
        if not eff_title and eff_count is None and not eff_avatar:
            would_overwrite = (
                (bool(valid_title) and valid_title != prev_source_title)
                or (valid_count is not None and valid_count != prev_count)
                or (bool(valid_avatar) and avatar_update != prev_avatar)
            )
            return "SKIP:STALE" if would_overwrite else "UNCHANGED"
    else:
        eff_title = valid_title
        eff_count = valid_count
        eff_avatar = valid_avatar
        eff_avatar_update = avatar_update

    next_display_name = eff_title or prev_source_title or f"Nhom Zalo {tid[-6:]}"
    will_upgrade_placeholder_customer = bool(
        eff_title and is_generated_zalo_placeholder_name(conv.customer_name, tid, is_group=True)
    )
    auto_copied_to_store = ""
    if will_upgrade_placeholder_customer:
        auto_copied_to_store = eff_title[:200]
    elif (
        existing_ctx is not None
        and not prev_auto_copied
        and prev_source_title
        and not is_generated_zalo_placeholder_name(prev_source_title, tid, is_group=True)
        and (conv.customer_name or "").strip().casefold() == prev_source_title.casefold()
    ):
        auto_copied_to_store = (conv.customer_name or "").strip()

    changed = (
        existing_ctx is None
        or existing_ctx.provider != expected_provider
        or existing_ctx.native_thread_id != tid
        or (bool(eff_title) and existing_ctx.display_name != next_display_name)
        or (eff_count is not None and eff_count != prev_count)
        or (bool(eff_avatar) and eff_avatar_update != prev_avatar)
        or will_upgrade_placeholder_customer
        or (bool(auto_copied_to_store) and auto_copied_to_store != prev_auto_copied)
    )
    if not changed:
        return "UNCHANGED"

    if dry_run:
        return "UPDATED"

    if will_upgrade_placeholder_customer:
        conv.customer_name = eff_title[:200]

    new_evidence: dict[str, Any] = dict(existing_ev)
    new_evidence["threadType"] = existing_ev.get("threadType") or "1"
    if eff_title:
        new_evidence["threadName"] = eff_title
    if eff_avatar:
        new_evidence["groupAvatar"] = eff_avatar_update
    if eff_count is not None:
        new_evidence["memberCount"] = eff_count
    if auto_copied_to_store:
        new_evidence["autoCopiedCustomerName"] = auto_copied_to_store
    if incoming_obs is not None and (existing_obs_ms is None or incoming_obs >= existing_obs_ms):
        new_evidence["backfillObservedAtMs"] = incoming_obs
    elif existing_obs_ms is not None and "backfillObservedAtMs" not in new_evidence:
        new_evidence["backfillObservedAtMs"] = existing_obs_ms

    upsert_conversation_context(
        db,
        conversation_id=conv.id,
        peer_kind="GROUP",
        thread_type=str(new_evidence.get("threadType") or "1"),
        native_thread_id=tid,
        display_name=next_display_name,
        provider=expected_provider,
        evidence=new_evidence,
    )
    return "UPDATED"


def _apply_album_backfill_item(
    db: Session,
    *,
    pinned_account_id: str,
    pinned_prefix: str,
    item: Mapping[str, Any],
    dry_run: bool,
) -> str:
    """Apply one authoritative album metadata repair on an existing message. Returns outcome token."""
    raw_tid = item.get("thread_id") if "thread_id" in item else item.get("threadId")
    raw_mid = (
        item.get("external_msg_id")
        if "external_msg_id" in item
        else (item.get("msg_id") if "msg_id" in item else item.get("msgId"))
    )
    if (
        raw_tid is None
        or isinstance(raw_tid, bool)
        or not isinstance(raw_tid, (str, int))
        or raw_mid is None
        or isinstance(raw_mid, bool)
        or not isinstance(raw_mid, (str, int))
    ):
        return "REJECT:INVALID_MESSAGE_REF"
    tid = str(raw_tid).strip()
    ext_mid = str(raw_mid).strip()
    if not tid or len(tid) > 128 or ":" in tid or not ext_mid or len(ext_mid) > 128:
        return "REJECT:INVALID_MESSAGE_REF"

    conv, err = _find_owned_conversation(
        db, pinned_account_id=pinned_account_id, pinned_prefix=pinned_prefix, tid=tid
    )
    if err is not None or conv is None:
        return f"REJECT:{err or 'TARGET_NOT_FOUND'}"

    msg_matches = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.account_id == pinned_account_id,
            Message.external_msg_id == ext_mid,
        )
        .limit(2)
        .all()
    )
    if not msg_matches:
        return "REJECT:MESSAGE_NOT_FOUND"
    if len(msg_matches) > 1:
        return "REJECT:AMBIGUOUS_MESSAGE"
    msg = msg_matches[0]

    norm_mm = _normalize_media_metadata(item, None)
    norm_layout = norm_mm.get("album_layout") if isinstance(norm_mm, Mapping) else None
    if not isinstance(norm_layout, Mapping):
        return "REJECT:INVALID_ALBUM_LAYOUT"

    raw_obs = item.get("observed_at_ms") if "observed_at_ms" in item else item.get("observedAtMs")
    if raw_obs is not None and _clean_nonneg_int(raw_obs) is None:
        return "REJECT:INVALID_OBSERVED_AT"
    incoming_obs = _clean_nonneg_int(raw_obs)

    mc = db.get(MessageContent, msg.id)
    info = _safe_json_obj(mc.metadata_json if mc is not None else None)
    if is_recalled_message_meta(mc, info):
        return "SKIP:RECALLED"

    raw_sender_id = item.get("sender_id") if "sender_id" in item else item.get("senderId")
    valid_sender_id = _is_valid_sender_id(raw_sender_id) if raw_sender_id is not None else None
    if raw_sender_id is not None and valid_sender_id is None and str(raw_sender_id).strip():
        return "REJECT:INVALID_SENDER_ID"

    cur_mm = info.get("media_metadata") if isinstance(info.get("media_metadata"), dict) else {}
    cur_layout = cur_mm.get("album_layout") if isinstance(cur_mm.get("album_layout"), dict) else None
    existing_sender = (mc.sender_id or "").strip() if mc is not None else ""
    will_fill_sender = bool(valid_sender_id and not existing_sender)

    existing_obs_ms = _extract_album_existing_obs_ms(
        msg, info, has_existing_layout=cur_layout is not None
    )
    is_stale = bool(
        existing_obs_ms is not None and (incoming_obs is None or incoming_obs < existing_obs_ms)
    )

    if cur_layout is not None and is_stale:
        # Never overwrite an existing fresher/timestamped layout; still allow safe fill of missing sender_id.
        if not will_fill_sender:
            return "SKIP:STALE" if cur_layout != dict(norm_layout) else "UNCHANGED"
        apply_layout = False
    else:
        apply_layout = cur_layout != dict(norm_layout)

    if not apply_layout and not will_fill_sender:
        return "UNCHANGED"

    if dry_run:
        return "UPDATED"

    if mc is None:
        mc = MessageContent(
            message_id=msg.id,
            content_kind="IMAGE",
            media_urls_json="[]",
            caption_text=msg.content_text or "",
            sender_id=valid_sender_id,
            metadata_json="{}",
        )
        db.add(mc)
    elif will_fill_sender:
        mc.sender_id = valid_sender_id

    if apply_layout:
        updated_mm = dict(cur_mm)
        updated_mm["album_layout"] = dict(norm_layout)
        info["media_metadata"] = updated_mm
        if incoming_obs is not None and (existing_obs_ms is None or incoming_obs >= existing_obs_ms):
            info["backfill_album_observed_at_ms"] = incoming_obs
        elif existing_obs_ms is not None and "backfill_album_observed_at_ms" not in info:
            info["backfill_album_observed_at_ms"] = existing_obs_ms
    mc.metadata_json = json.dumps(info, ensure_ascii=False)
    return "UPDATED"


def _persist_stopped_checkpoint(
    db: Session,
    *,
    pinned_conn_id: str,
    pinned_account_id: str,
    pinned_connector_type: str,
    cp_id: str,
    expected_target: str,
    cursor: str | None,
) -> None:
    _assert_clean_session_for_write(db)
    try:
        cp_stop = _verify_pinned_binding_and_checkpoint(
            db,
            pinned_conn_id=pinned_conn_id,
            pinned_account_id=pinned_account_id,
            pinned_connector_type=pinned_connector_type,
            cp_id=cp_id,
            expected_target=expected_target,
        )
        if cp_stop is None:
            cp_stop = SyncCheckpoint(
                id=cp_id,
                source_type=_CHECKPOINT_SOURCE_TYPE,
                target_id=expected_target,
                status="STOPPED",
                last_cursor=cursor,
            )
            db.add(cp_stop)
        else:
            cp_stop.status = "STOPPED"
        cp_stop.updated_at = utcnow()
        db.commit()
    except Exception:
        db.rollback()
        raise


def run_connection_metadata_backfill(
    db: Session,
    connection_id: str,
    page_source: PageSourceFn,
    *,
    scope: str = "all",
    dry_run: bool = True,
    page_size: int = 50,
    max_pages: int = 10,
    max_items: int = 500,
    resume: bool = True,
    start_cursor: str | None = None,
    should_stop: Callable[[], bool] | None = None,
    pace: Callable[[int, float], None] | None = None,
    min_interval_seconds: float = 0.0,
) -> BackfillReport:
    """Run bounded, resumable, connection-scoped metadata backfill over an injected page source.

    Defaults to ``dry_run=True`` (zero DB writes). When ``dry_run=False``, requires a clean
    dedicated session with no pending/dirty/deleted/uncommitted caller state, commits each page
    atomically with its ``SyncCheckpoint`` advancement, and rolls back cleanly on any error or
    connection binding drift.
    """
    if scope not in _VALID_SCOPES:
        raise BackfillScopeError("INVALID_SCOPE")
    if not isinstance(dry_run, bool):
        raise BackfillScopeError("INVALID_DRY_RUN")
    _require_int_in_range(page_size, 1, _MAX_PAGE_SIZE, "INVALID_PAGE_SIZE")
    _require_int_in_range(max_pages, 1, _MAX_PAGES, "INVALID_MAX_PAGES")
    _require_int_in_range(max_items, 1, _MAX_ITEMS, "INVALID_MAX_ITEMS")
    if (
        isinstance(min_interval_seconds, bool)
        or not isinstance(min_interval_seconds, (int, float))
        or not math.isfinite(min_interval_seconds)
        or min_interval_seconds < 0
    ):
        raise BackfillScopeError("INVALID_MIN_INTERVAL")
    if start_cursor is not None and (not isinstance(start_cursor, str) or len(start_cursor) > 512):
        raise BackfillScopeError("INVALID_START_CURSOR")

    # H1: Reject any dirty or in-transaction caller session BEFORE any query, commit, or rollback.
    if not dry_run:
        _assert_clean_session_for_write(db)

    was_in_tx = db.in_transaction()
    try:
        with db.no_autoflush:
            pinned_conn_id, pinned_account_id, pinned_connector_type = _resolve_verified_connection(
                db, connection_id
            )
            pinned_prefix = _thread_prefix_for_parts(pinned_connector_type, pinned_conn_id)
            cp_id = _checkpoint_id_for(pinned_conn_id, scope)
            expected_target = _checkpoint_target_for(pinned_conn_id, pinned_account_id)
            cp = db.get(SyncCheckpoint, cp_id)
            if cp is not None and cp.target_id != expected_target:
                raise BackfillScopeError("CHECKPOINT_SCOPE_MISMATCH")

            cursor = (
                start_cursor
                if start_cursor is not None
                else (cp.last_cursor if (resume and cp is not None) else None)
            )
            report = BackfillReport(
                connection_id=pinned_conn_id,
                account_id=pinned_account_id,
                scope=scope,
                dry_run=dry_run,
                checkpoint_id=cp_id,
                status="DRY_RUN" if dry_run else "COMPLETED",
                start_cursor=cursor,
                next_cursor=cursor,
            )
    finally:
        # In write mode (was_in_tx was guaranteed False), close the initial read-only lookup transaction
        # so the session enters the page loop clean across callbacks.
        if not dry_run:
            _end_readonly_tx_if_we_started_it(db, was_in_tx=False)

    last_page_ts: float | None = None

    try:
        for page_idx in range(max_pages):
            if report.items_processed >= max_items:
                report.status = "DRY_RUN" if dry_run else "LIMIT_REACHED"
                break
            if should_stop is not None and should_stop():
                report.status = "STOPPED"
                if not dry_run:
                    _persist_stopped_checkpoint(
                        db,
                        pinned_conn_id=pinned_conn_id,
                        pinned_account_id=pinned_account_id,
                        pinned_connector_type=pinned_connector_type,
                        cp_id=cp_id,
                        expected_target=expected_target,
                        cursor=cursor,
                    )
                break

            if page_idx > 0 and min_interval_seconds > 0:
                now_mono = time.monotonic()
                elapsed = (
                    (now_mono - last_page_ts)
                    if last_page_ts is not None
                    else float(min_interval_seconds)
                )
                wait_s = max(0.0, float(min_interval_seconds) - elapsed)
                if wait_s > 0:
                    if pace is not None:
                        pace(page_idx, wait_s)
                    else:
                        time.sleep(wait_s)
            elif page_idx > 0 and pace is not None:
                pace(page_idx, 0.0)

            # M2: Recheck stop AFTER pacing and BEFORE fetching the next page.
            if should_stop is not None and should_stop():
                report.status = "STOPPED"
                if not dry_run:
                    _persist_stopped_checkpoint(
                        db,
                        pinned_conn_id=pinned_conn_id,
                        pinned_account_id=pinned_account_id,
                        pinned_connector_type=pinned_connector_type,
                        cp_id=cp_id,
                        expected_target=expected_target,
                        cursor=cursor,
                    )
                break

            fetch_size = min(page_size, max_items - report.items_processed)
            page = _coerce_page(page_source(cursor, fetch_size))
            last_page_ts = time.monotonic()

            if len(page.items) > fetch_size:
                raise BackfillScopeError("PAGE_EXCEEDS_REQUESTED_SIZE")
            if page.has_more and (not page.next_cursor or page.next_cursor == cursor):
                raise BackfillScopeError("INVALID_NEXT_CURSOR")

            report.pages_fetched += 1

            # H1: Re-assert clean session after callbacks (should_stop/pace/page_source) before write tx.
            if not dry_run:
                _assert_clean_session_for_write(db)

            page_groups_updated = 0
            page_groups_unchanged = 0
            page_albums_updated = 0
            page_albums_unchanged = 0
            page_skipped_recalled = 0
            page_skipped_stale = 0
            page_rejections: list[str] = []

            try:
                ctx_mgr = db.no_autoflush if dry_run else _noop_context()
                with ctx_mgr:
                    # H2: Re-verify fresh connection binding & checkpoint scope BEFORE any page mutation.
                    _verify_pinned_binding_and_checkpoint(
                        db,
                        pinned_conn_id=pinned_conn_id,
                        pinned_account_id=pinned_account_id,
                        pinned_connector_type=pinned_connector_type,
                        cp_id=cp_id,
                        expected_target=expected_target,
                    )

                    for raw_item in page.items:
                        if not isinstance(raw_item, Mapping):
                            page_rejections.append("MALFORMED_ITEM")
                            continue
                        item_conn = raw_item.get("connection_id")
                        if item_conn is not None and str(item_conn).strip() != pinned_conn_id:
                            page_rejections.append("FOREIGN_SCOPE")
                            continue
                        item_acc = raw_item.get("account_id")
                        if item_acc is not None and str(item_acc).strip() != pinned_account_id:
                            page_rejections.append("FOREIGN_SCOPE")
                            continue

                        kind = str(raw_item.get("kind") or "").strip().lower()
                        if kind == "group" and scope in ("all", "groups"):
                            outcome = _apply_group_backfill_item(
                                db,
                                pinned_account_id=pinned_account_id,
                                pinned_connector_type=pinned_connector_type,
                                pinned_prefix=pinned_prefix,
                                item=raw_item,
                                dry_run=dry_run,
                            )
                            if outcome == "UPDATED":
                                page_groups_updated += 1
                            elif outcome == "UNCHANGED":
                                page_groups_unchanged += 1
                            elif outcome == "SKIP:STALE":
                                page_skipped_stale += 1
                            elif outcome.startswith("REJECT:"):
                                page_rejections.append(outcome.split(":", 1)[1])
                        elif kind == "album" and scope in ("all", "albums"):
                            outcome = _apply_album_backfill_item(
                                db,
                                pinned_account_id=pinned_account_id,
                                pinned_prefix=pinned_prefix,
                                item=raw_item,
                                dry_run=dry_run,
                            )
                            if outcome == "UPDATED":
                                page_albums_updated += 1
                            elif outcome == "UNCHANGED":
                                page_albums_unchanged += 1
                            elif outcome == "SKIP:RECALLED":
                                page_skipped_recalled += 1
                            elif outcome == "SKIP:STALE":
                                page_skipped_stale += 1
                            elif outcome.startswith("REJECT:"):
                                page_rejections.append(outcome.split(":", 1)[1])
                        else:
                            page_rejections.append("UNSUPPORTED_KIND")

                    next_cursor = page.next_cursor if page.has_more else None
                    if not dry_run:
                        cp_row = _verify_pinned_binding_and_checkpoint(
                            db,
                            pinned_conn_id=pinned_conn_id,
                            pinned_account_id=pinned_account_id,
                            pinned_connector_type=pinned_connector_type,
                            cp_id=cp_id,
                            expected_target=expected_target,
                        )
                        if cp_row is None:
                            cp_row = SyncCheckpoint(
                                id=cp_id,
                                source_type=_CHECKPOINT_SOURCE_TYPE,
                                target_id=expected_target,
                            )
                            db.add(cp_row)
                        cp_row.status = "RUNNING" if page.has_more else "COMPLETED"
                        cp_row.last_cursor = next_cursor
                        cp_row.conversations_synced = (
                            int(cp_row.conversations_synced or 0) + page_groups_updated
                        )
                        cp_row.messages_synced = (
                            int(cp_row.messages_synced or 0) + page_albums_updated
                        )
                        cp_row.last_synced_at = utcnow()
                        cp_row.last_error = None
                        cp_row.updated_at = utcnow()
                        db.commit()
            except Exception:
                if not dry_run:
                    db.rollback()
                raise

            report.items_processed += len(page.items)
            report.groups_updated += page_groups_updated
            report.groups_unchanged += page_groups_unchanged
            report.albums_updated += page_albums_updated
            report.albums_unchanged += page_albums_unchanged
            report.skipped_recalled += page_skipped_recalled
            report.skipped_stale += page_skipped_stale
            for r in page_rejections:
                report.record_rejection(r)
            cursor = page.next_cursor if page.has_more else None
            report.next_cursor = cursor
            report.has_more = bool(page.has_more)

            if not page.has_more:
                report.status = "DRY_RUN" if dry_run else "COMPLETED"
                break
        else:
            if report.has_more:
                report.status = "DRY_RUN" if dry_run else "LIMIT_REACHED"

        return report
    finally:
        if dry_run:
            _end_readonly_tx_if_we_started_it(db, was_in_tx=was_in_tx)


class _noop_context:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: object) -> None:
        return None


__all__ = [
    "BackfillPage",
    "BackfillReport",
    "BackfillScopeError",
    "InventoryReport",
    "inventory_connection_inbox_metadata",
    "run_connection_metadata_backfill",
]
