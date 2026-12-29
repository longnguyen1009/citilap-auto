"""Read-only session ownership classification for enabled `zalo_ctdozlite` connections.

Enforces single-owner invariants across Mini PC supervised headless processes,
legacy local single-port bindings, and remote Desk relay connections without
mutating database state, ORM identity maps, or launching processes.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from sqlalchemy.orm import Session

from app.core.models import ExternalConnection

MANAGED_META_KEY = "managed_supervisor"
LOCAL_PORT_MIN = 17890
LOCAL_PORT_MAX = 17909
_UIN_RE = re.compile(r"[1-9][0-9]{0,23}")


class ZaloSessionOwnerKind(str, Enum):
    SUPERVISED_HEADLESS = "SUPERVISED_HEADLESS"
    LEGACY_LOCAL = "LEGACY_LOCAL"
    DESK_RELAY = "DESK_RELAY"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class ZaloConnectionSnapshot:
    """Narrow detached read-only snapshot of an ExternalConnection row (no credentials)."""

    id: str
    connector_type: str | None
    enabled: bool
    account_id: str | None
    external_id: str | None
    meta_json: str | None


@dataclass(frozen=True)
class ZaloSessionOwnership:
    connection_id: str
    account_id: str
    uin: str
    owner_kind: ZaloSessionOwnerKind
    command_path: str
    receive_path: str
    allows_managed_supervisor: bool
    allows_direct_http: bool
    allows_relay_lease: bool
    port: int | None = None
    binding: tuple[str, str, str, int, str] | None = None
    reason: str = "OK"
    conflicting_connection_ids: tuple[str, ...] = ()


def is_valid_zalo_uin(raw: Any) -> bool:
    return isinstance(raw, str) and bool(_UIN_RE.fullmatch(raw))


def parse_strict_meta_json(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Parse connection meta_json strictly; reject non-object or malformed JSON."""
    if raw is None:
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if isinstance(raw, str):
        if not raw.strip():
            return {}, None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None, "META_JSON_INVALID"
        if not isinstance(parsed, dict):
            return None, "META_JSON_INVALID"
        return parsed, None
    return None, "META_JSON_INVALID"


def parse_strict_relay_mode(meta: dict[str, Any]) -> tuple[bool | None, str | None]:
    """Return strict bool relay_mode (absent -> False); reject non-bool values."""
    if "relay_mode" not in meta:
        return False, None
    raw = meta["relay_mode"]
    if type(raw) is bool:
        return raw, None
    return None, "MALFORMED_RELAY_MODE"


def _is_valid_local_port(raw_port: Any) -> bool:
    return type(raw_port) is int and LOCAL_PORT_MIN <= raw_port <= LOCAL_PORT_MAX


def extract_strict_managed_binding(
    conn: ExternalConnection | ZaloConnectionSnapshot | None,
) -> tuple[str, str, str, int, str] | None:
    """Return exact (conn_id, account_id, uin, port, generation) only when explicitly enrolled and intact."""
    if conn is None or conn.connector_type != "zalo_ctdozlite" or not conn.enabled:
        return None
    uin = conn.external_id
    if not is_valid_zalo_uin(uin):
        return None
    assert isinstance(uin, str)
    account_id = conn.account_id
    if not isinstance(account_id, str) or account_id != f"acc_zalo_{uin}":
        return None
    meta, meta_err = parse_strict_meta_json(conn.meta_json)
    if meta_err is not None or meta is None:
        return None
    relay_mode, relay_err = parse_strict_relay_mode(meta)
    if relay_err is not None or relay_mode is not False:
        return None
    port = meta.get("api_port")
    if not _is_valid_local_port(port):
        return None
    enrolled = meta.get(MANAGED_META_KEY)
    if not isinstance(enrolled, dict) or enrolled.get("enrolled") is not True:
        return None
    if (
        enrolled.get("connection_id") != conn.id
        or enrolled.get("account_id") != account_id
        or enrolled.get("uin") != uin
        or type(enrolled.get("port")) is not int
        or enrolled.get("port") != port
    ):
        return None
    generation = str(enrolled.get("generation") or enrolled.get("enrolled_at") or "").strip()
    return (conn.id, account_id, uin, int(port), generation)


def _to_snapshot(row: ExternalConnection | ZaloConnectionSnapshot) -> ZaloConnectionSnapshot:
    if isinstance(row, ZaloConnectionSnapshot):
        return row
    return ZaloConnectionSnapshot(
        id=str(row.id or ""),
        connector_type=row.connector_type,
        enabled=bool(row.enabled),
        account_id=row.account_id,
        external_id=row.external_id,
        meta_json=row.meta_json,
    )


def list_enabled_zalo_connections(db: Session) -> list[ZaloConnectionSnapshot]:
    """Narrow read-only column query returning detached snapshots without touching the ORM identity map."""
    rows = (
        db.query(
            ExternalConnection.id,
            ExternalConnection.connector_type,
            ExternalConnection.enabled,
            ExternalConnection.account_id,
            ExternalConnection.external_id,
            ExternalConnection.meta_json,
        )
        .filter(
            ExternalConnection.connector_type == "zalo_ctdozlite",
            ExternalConnection.enabled.is_(True),
        )
        .order_by(ExternalConnection.id.asc())
        .all()
    )
    return [
        ZaloConnectionSnapshot(
            id=str(r[0] or ""),
            connector_type=r[1],
            enabled=bool(r[2]),
            account_id=r[3],
            external_id=r[4],
            meta_json=r[5],
        )
        for r in rows
    ]


def _blocked(
    *,
    connection_id: str,
    account_id: str,
    uin: str,
    reason: str,
    port: int | None = None,
    conflicting_connection_ids: Sequence[str] = (),
) -> ZaloSessionOwnership:
    return ZaloSessionOwnership(
        connection_id=connection_id,
        account_id=account_id,
        uin=uin,
        owner_kind=ZaloSessionOwnerKind.BLOCKED,
        command_path="NONE",
        receive_path="NONE",
        allows_managed_supervisor=False,
        allows_direct_http=False,
        allows_relay_lease=False,
        port=port,
        binding=None,
        reason=reason,
        conflicting_connection_ids=tuple(sorted(set(conflicting_connection_ids))),
    )


def classify_zalo_session_owner(
    db: Session,
    conn: ExternalConnection | ZaloConnectionSnapshot | None,
    *,
    enabled_rows: Sequence[ExternalConnection | ZaloConnectionSnapshot] | None = None,
) -> ZaloSessionOwnership:
    """Classify the single-owner mode from the actual fresh enabled DB row (strictly read-only)."""
    if conn is None or not isinstance(conn.id, str) or not conn.id:
        return _blocked(connection_id="", account_id="", uin="", reason="CONNECTION_NOT_FOUND")
    conn_id = conn.id

    snapshots = (
        [_to_snapshot(r) for r in enabled_rows]
        if enabled_rows is not None
        else list_enabled_zalo_connections(db)
    )
    fresh_by_id = {r.id: r for r in snapshots}
    fresh_conn = fresh_by_id.get(conn_id)
    if fresh_conn is None:
        raw_row = (
            db.query(
                ExternalConnection.connector_type,
                ExternalConnection.account_id,
                ExternalConnection.external_id,
            )
            .filter(ExternalConnection.id == conn_id)
            .first()
        )
        if raw_row is None:
            return _blocked(connection_id=conn_id, account_id="", uin="", reason="CONNECTION_NOT_FOUND")
        raw_type, raw_acc_val, raw_uin_val = raw_row
        raw_acc = raw_acc_val if isinstance(raw_acc_val, str) else ""
        raw_uin = raw_uin_val if isinstance(raw_uin_val, str) else ""
        if raw_type != "zalo_ctdozlite":
            return _blocked(connection_id=conn_id, account_id=raw_acc, uin=raw_uin, reason="UNSUPPORTED_CONNECTOR")
        return _blocked(connection_id=conn_id, account_id=raw_acc, uin=raw_uin, reason="CONNECTION_DISABLED")

    raw_uin = fresh_conn.external_id if isinstance(fresh_conn.external_id, str) else ""
    raw_acc = fresh_conn.account_id if isinstance(fresh_conn.account_id, str) else ""
    if not is_valid_zalo_uin(fresh_conn.external_id):
        return _blocked(connection_id=conn_id, account_id=raw_acc, uin=raw_uin, reason="INVALID_UIN")
    uin = raw_uin
    if not isinstance(fresh_conn.account_id, str) or fresh_conn.account_id != f"acc_zalo_{uin}":
        return _blocked(connection_id=conn_id, account_id=raw_acc, uin=uin, reason="ACCOUNT_UIN_MISMATCH")
    account_id = raw_acc

    meta, meta_err = parse_strict_meta_json(fresh_conn.meta_json)
    if meta_err is not None or meta is None:
        return _blocked(connection_id=conn_id, account_id=account_id, uin=uin, reason="META_JSON_INVALID")
    relay_mode, relay_err = parse_strict_relay_mode(meta)
    if relay_err is not None or relay_mode is None:
        return _blocked(connection_id=conn_id, account_id=account_id, uin=uin, reason="MALFORMED_RELAY_MODE")

    same_account_others = [r for r in snapshots if r.id != conn_id and r.account_id == account_id]
    same_uin_others = [r for r in snapshots if r.id != conn_id and r.external_id == uin]
    conflict_map = {r.id: r for r in (*same_account_others, *same_uin_others)}
    if conflict_map:
        has_local_relay_split = False
        for other in conflict_map.values():
            other_meta, other_meta_err = parse_strict_meta_json(other.meta_json)
            if other_meta_err is None and other_meta is not None:
                other_relay, other_relay_err = parse_strict_relay_mode(other_meta)
                if other_relay_err is None and other_relay is not None and other_relay != relay_mode:
                    has_local_relay_split = True
                    break
        if has_local_relay_split:
            reason = "AMBIGUOUS_LOCAL_RELAY_SPLIT"
        elif same_account_others and same_uin_others:
            reason = "AMBIGUOUS_ACCOUNT_AND_UIN"
        elif same_account_others:
            reason = "AMBIGUOUS_ACCOUNT_BINDING"
        else:
            reason = "AMBIGUOUS_UIN_BINDING"
        return _blocked(
            connection_id=conn_id,
            account_id=account_id,
            uin=uin,
            reason=reason,
            conflicting_connection_ids=list(conflict_map.keys()),
        )

    raw_managed = meta.get(MANAGED_META_KEY)
    if relay_mode is True:
        if MANAGED_META_KEY in meta and raw_managed is not None:
            if not isinstance(raw_managed, dict):
                return _blocked(
                    connection_id=conn_id,
                    account_id=account_id,
                    uin=uin,
                    reason="MANAGED_METADATA_INVALID",
                )
            if "enrolled" in raw_managed and type(raw_managed.get("enrolled")) is not bool:
                return _blocked(
                    connection_id=conn_id,
                    account_id=account_id,
                    uin=uin,
                    reason="MANAGED_METADATA_INVALID",
                )
            if raw_managed.get("enrolled") is True:
                return _blocked(
                    connection_id=conn_id,
                    account_id=account_id,
                    uin=uin,
                    reason="CONFLICTING_RELAY_AND_MANAGED",
                )
        return ZaloSessionOwnership(
            connection_id=conn_id,
            account_id=account_id,
            uin=uin,
            owner_kind=ZaloSessionOwnerKind.DESK_RELAY,
            command_path="DESK_RELAY_LEASE",
            receive_path="DESK_RELAY_PUSH",
            allows_managed_supervisor=False,
            allows_direct_http=False,
            allows_relay_lease=True,
            port=None,
            binding=None,
            reason="OK",
        )

    raw_port = meta.get("api_port")
    if not _is_valid_local_port(raw_port):
        return _blocked(connection_id=conn_id, account_id=account_id, uin=uin, reason="INVALID_LOCAL_PORT")
    port = int(raw_port)

    port_conflicts: list[str] = []
    for other in snapshots:
        if other.id == conn_id:
            continue
        other_meta, other_meta_err = parse_strict_meta_json(other.meta_json)
        if other_meta_err is not None or other_meta is None:
            continue
        other_relay, _other_relay_err = parse_strict_relay_mode(other_meta)
        if other_relay is True:
            continue
        other_port = other_meta.get("api_port")
        if _is_valid_local_port(other_port) and int(other_port) == port:
            port_conflicts.append(other.id)
    if port_conflicts:
        return _blocked(
            connection_id=conn_id,
            account_id=account_id,
            uin=uin,
            reason="LOCAL_PORT_CONFLICT",
            port=port,
            conflicting_connection_ids=port_conflicts,
        )

    if MANAGED_META_KEY in meta and raw_managed is not None:
        if not isinstance(raw_managed, dict):
            return _blocked(
                connection_id=conn_id,
                account_id=account_id,
                uin=uin,
                reason="MANAGED_METADATA_INVALID",
                port=port,
            )
        if "enrolled" in raw_managed and type(raw_managed.get("enrolled")) is not bool:
            return _blocked(
                connection_id=conn_id,
                account_id=account_id,
                uin=uin,
                reason="MANAGED_METADATA_INVALID",
                port=port,
            )
        if raw_managed.get("enrolled") is True:
            binding = extract_strict_managed_binding(fresh_conn)
            if binding is None:
                return _blocked(
                    connection_id=conn_id,
                    account_id=account_id,
                    uin=uin,
                    reason="MANAGED_BINDING_MISMATCH",
                    port=port,
                )
            return ZaloSessionOwnership(
                connection_id=conn_id,
                account_id=account_id,
                uin=uin,
                owner_kind=ZaloSessionOwnerKind.SUPERVISED_HEADLESS,
                command_path="DIRECT_HTTP",
                receive_path="BRIDGE_MANAGED_HEADLESS_POLL",
                allows_managed_supervisor=True,
                allows_direct_http=True,
                allows_relay_lease=False,
                port=port,
                binding=binding,
                reason="OK",
            )

    return ZaloSessionOwnership(
        connection_id=conn_id,
        account_id=account_id,
        uin=uin,
        owner_kind=ZaloSessionOwnerKind.LEGACY_LOCAL,
        command_path="DIRECT_HTTP",
        receive_path="BRIDGE_LOCAL_POLL",
        allows_managed_supervisor=False,
        allows_direct_http=True,
        allows_relay_lease=False,
        port=port,
        binding=None,
        reason="OK",
    )


def classify_all_enabled_zalo_sessions(db: Session) -> dict[str, ZaloSessionOwnership]:
    """Classify all enabled `zalo_ctdozlite` rows in a single read-only pass."""
    snapshots = list_enabled_zalo_connections(db)
    return {
        snap.id: classify_zalo_session_owner(db, snap, enabled_rows=snapshots)
        for snap in snapshots
    }
