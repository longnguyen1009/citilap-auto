"""Loopback-only lookup for a live, supervisor-owned Desk process."""
from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.connectors import ctdozlite
from app.connectors.ctdozlite_supervisor import (
    MANAGED_META_KEY, ZaloProcessSupervisor, extract_valid_enrollment, is_restore_quarantine_blocking,
)
from app.core.engine import acquire_account_lock, is_stop_all_enabled, release_account_lock
from app.core.phone_lookup import PhoneLookupResult, connection_for_account, normalize_phone


@dataclass(frozen=True)
class ManagedLookupBinding:
    account_id: str
    connection_id: str
    uin: str
    port: int
    lookup_token: str = field(repr=False)


class ManagedPhoneLookupAdapter:
    def __init__(
        self,
        resolve_binding: Callable[[str, str], ManagedLookupBinding | None],
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._resolve = resolve_binding
        self._transport = transport

    def lookup(self, account_id: str, connection_id: str, uin: str, phone: str) -> PhoneLookupResult:
        try:
            binding = self._resolve(account_id, connection_id)
            if (
                binding is None or binding.account_id != account_id or binding.connection_id != connection_id
                or binding.uin != uin or account_id != f"acc_zalo_{uin}"
                or not uin.isascii() or not uin.isdigit() or not 1 <= len(uin) <= 24
                or type(binding.port) is not int or not 17890 <= binding.port <= 17909
                or len(binding.lookup_token) < 32 or not binding.lookup_token.isascii()
                or any(not 33 <= ord(ch) <= 126 for ch in binding.lookup_token)
            ):
                return PhoneLookupResult("OFFLINE")
            normalized = normalize_phone(phone)
            # No user-supplied URL, redirects, proxy, general API token or retry.
            with httpx.Client(transport=self._transport, trust_env=False, follow_redirects=False, timeout=12.0) as client:
                response = client.post(
                    f"http://127.0.0.1:{binding.port}/api/v1/lookup/phone",
                    headers={"Authorization": f"Bearer {binding.lookup_token}"},
                    json={"uin": uin, "phone": normalized},
                )
            if response.status_code == 429:
                return PhoneLookupResult("RATE_LIMITED")
            if response.status_code != 200:
                return PhoneLookupResult("OFFLINE")
            data = response.json()
            if not isinstance(data, dict) or data.get("uin") != uin:
                return PhoneLookupResult("OFFLINE")
            if data == {"status": "NOT_FOUND", "uin": uin}:
                return PhoneLookupResult("NOT_FOUND")
            if set(data) != {"status", "uin", "uid", "display_name"} or data["status"] != "FOUND":
                return PhoneLookupResult("OFFLINE")
            uid, name = data["uid"], data["display_name"]
            if not isinstance(uid, str) or not uid.isascii() or not uid.isdigit() or not 1 <= len(uid) <= 64:
                return PhoneLookupResult("OFFLINE")
            if not isinstance(name, str) or len(name) > 200:
                return PhoneLookupResult("OFFLINE")
            return PhoneLookupResult("FOUND", uid, name)
        except Exception:
            # Provider errors may contain private phone/profile details; return
            # only the typed failure, never log or propagate the raw exception.
            return PhoneLookupResult("OFFLINE")


class SupervisedPhoneLookup:
    """Request-scoped. No credential leaves the owning Bridge process except to its child."""

    def __init__(self, db: Session, supervisor: ZaloProcessSupervisor) -> None:
        self.db = db
        self.supervisor = supervisor

    def _resolve(self, account_id: str, connection_id: str) -> ManagedLookupBinding | None:
        try:
            conn = connection_for_account(self.db, account_id)
            binding = extract_valid_enrollment(conn)
            if not binding or conn.id != connection_id or not binding[4] or is_stop_all_enabled(self.db):
                return None
            enrolled_at = ctdozlite._safe_meta_dict(conn.meta_json)[MANAGED_META_KEY].get("enrolled_at")
            if is_restore_quarantine_blocking(self.db, authorized_at=enrolled_at if type(enrolled_at) is int else None):
                return None
            child = self.supervisor.get_owned_child(connection_id)
            if child is None or child.binding != binding or not child.lookup_token:
                return None
            verified = child.lookup_verified_at
            if verified is None or not 0 <= time.monotonic() - verified <= 60:
                return None
            ctdozlite.ensure_local_port_available(self.db, child.port, conn)
            if child.process.poll() is not None or ctdozlite._find_loopback_listener_pid(child.port) != child.pid:
                return None
            return ManagedLookupBinding(account_id, connection_id, child.uin, child.port, child.lookup_token)
        except (HTTPException, ctdozlite.PortConflict, OSError):
            return None

    def available(self, account_id: str, connection_id: str) -> bool:
        return self._resolve(account_id, connection_id) is not None

    def lookup(self, account_id: str, connection_id: str, uin: str, phone: str) -> PhoneLookupResult:
        # Called only after the request and quota reservation were committed.
        offline = PhoneLookupResult("OFFLINE")
        owner = "lookup:" + uuid.uuid4().hex
        lock = acquire_account_lock(self.db, account_id, owner, ttl_seconds=30)
        if lock is None:
            return offline
        generation = lock.lock_generation
        try:
            binding = self._resolve(account_id, connection_id)
            self.db.rollback()  # no transaction or row locks across the native request
            if not binding or binding.uin != uin:
                return offline
            adapter = ManagedPhoneLookupAdapter(lambda *_: binding)
            result = adapter.lookup(account_id, connection_id, uin, phone)
            if self._resolve(account_id, connection_id) != binding:
                return offline
        finally:
            self.db.rollback()
            # The synchronous adapter has closed its HTTP context, with no queued retry.
            released = release_account_lock(
                self.db, account_id, owner, generation,
                fence_callback=lambda aid, wid, gen: (aid, wid, gen) == (account_id, owner, generation),
            )
        return result if released else offline
