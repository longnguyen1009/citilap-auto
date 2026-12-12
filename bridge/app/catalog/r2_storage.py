"""
Optional Cloudflare R2 (S3-compatible) Object Storage Adapter for CitiLap Auto Media Library.

- Zero external SDK dependencies: signs `PUT` requests with pure-Python AWS Signature Version 4
  (`HMAC-SHA256`, region `auto`, service `s3`) over `httpx`.
- Seamless local fallback: when R2 credentials are empty (or offline test mode), media stays on
  local SSD (`data/media_library/`) and is served via `/api/media/files/{asset_id}`.
- When R2 is configured (`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
  `R2_BUCKET_NAME`, `R2_PUBLIC_BASE_URL`), uploaded laptop photos & VietQR deposit cards are
  automatically mirrored to Cloudflare R2 for fast public CDN delivery to Facebook/Zalo!
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.config import settings


def is_r2_configured() -> bool:
    return bool(
        settings.r2_account_id.strip()
        and settings.r2_access_key_id.strip()
        and settings.r2_secret_access_key.strip()
        and settings.r2_bucket_name.strip()
    )


def build_r2_object_key(file_name: str) -> str:
    clean = (file_name or "").strip().lstrip("/")
    return f"media/{clean}"


def build_r2_public_url(file_name: str) -> str | None:
    base = (settings.r2_public_base_url or "").strip().rstrip("/")
    if not base or not is_r2_configured():
        return None
    key = build_r2_object_key(file_name)
    return f"{base}/{quote(key, safe='/')}"


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str = "auto", service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def upload_bytes_to_r2(
    *,
    object_key: str,
    raw_bytes: bytes,
    content_type: str = "image/png",
    client: httpx.Client | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Upload raw image bytes to Cloudflare R2 via AWS SigV4 PUT."""
    if not is_r2_configured():
        return {"ok": False, "skipped": True, "reason": "R2_NOT_CONFIGURED"}

    account_id = settings.r2_account_id.strip()
    access_key = settings.r2_access_key_id.strip()
    secret_key = settings.r2_secret_access_key.strip()
    bucket = settings.r2_bucket_name.strip()
    clean_key = object_key.strip().lstrip("/")

    host = f"{account_id}.r2.cloudflarestorage.com"
    canonical_uri = f"/{quote(bucket, safe='')}/{quote(clean_key, safe='/')}"
    endpoint_url = f"https://{host}{canonical_uri}"

    ts = (now_utc or datetime.now(UTC)).astimezone(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(raw_bytes).hexdigest()

    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "content-type;host;x-amz-content-sha256;x-amz-date"
    canonical_request = f"PUT\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"

    credential_scope = f"{date_stamp}/auto/s3/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    signing_key = _sigv4_signing_key(secret_key, date_stamp, region="auto", service="s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    headers = {
        "Content-Type": content_type,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": auth_header,
    }

    own = client is None
    cli = client or httpx.Client(timeout=20.0)
    try:
        resp = cli.put(endpoint_url, content=raw_bytes, headers=headers)
        if 200 <= resp.status_code < 300:
            pub_base = (settings.r2_public_base_url or "").strip().rstrip("/")
            pub_url = f"{pub_base}/{quote(clean_key, safe='/')}" if pub_base else endpoint_url
            return {"ok": True, "object_key": clean_key, "public_url": pub_url}
        return {"ok": False, "error": f"R2 HTTP {resp.status_code}: {resp.text[:200]}"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if own:
            cli.close()
