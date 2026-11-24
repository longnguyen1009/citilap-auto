"""
Fernet encryption at rest for connector secrets (adapted from Javis OS server/secrets_store.py, MIT).

Stores a per-machine Fernet key at `<connectors_state_dir>/.secret_key` (mode 0600) so Meta
Page tokens, App secrets, and Meta Ads tokens are never persisted in plaintext in SQLite/Postgres.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

_fernet_cache: tuple[str, Fernet] | None = None


def _key_path() -> Path:
    base = Path(settings.connectors_state_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base / ".secret_key"


def _get_fernet() -> Fernet:
    global _fernet_cache
    kp = _key_path()
    kp_str = str(kp.resolve())
    if _fernet_cache is not None and _fernet_cache[0] == kp_str:
        return _fernet_cache[1]
    if kp.is_file():
        key = kp.read_bytes().strip()
    else:
        key = Fernet.generate_key()
        kp.write_bytes(key)
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
    f = Fernet(key)
    _fernet_cache = (kp_str, f)
    return f


def encrypt_secret(value: str) -> str:
    """Encrypt a secret string idempotently with `enc:` prefix."""
    if not value or value.startswith("enc:"):
        return value
    token = _get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return f"enc:{token}"


def decrypt_secret(value: str) -> str:
    """Decrypt an `enc:` secret string; returns empty string if key rotated or corrupted."""
    if not value:
        return ""
    if not value.startswith("enc:"):
        return value
    try:
        return _get_fernet().decrypt(value[4:].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def encrypt_credentials_dict(creds: dict[str, Any]) -> str:
    """Encrypt a JSON credentials payload into a single Fernet-wrapped ciphertext string."""
    raw = json.dumps(creds or {}, ensure_ascii=False)
    return encrypt_secret(raw)


def decrypt_credentials_dict(blob: str | None) -> dict[str, Any]:
    """Decrypt a Fernet-wrapped JSON credentials payload back into a dict."""
    if not blob:
        return {}
    plain = decrypt_secret(blob)
    if not plain:
        return {}
    try:
        parsed = json.loads(plain)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}
