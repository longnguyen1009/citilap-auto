"""P0.3 candidate loopback-only lookup adapter.

No production binding resolver is installed. The future supervisor must supply
a validated, current managed enrollment and a separate lookup-only credential.
This module never reads session files, recovers credentials or chooses a nick.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from app.core.phone_lookup import PhoneLookupResult, normalize_phone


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
