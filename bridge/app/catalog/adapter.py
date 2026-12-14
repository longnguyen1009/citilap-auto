"""CatalogAdapter Contract, Validation, Caching & Pre-Send Check (05-data-and-contracts.md §1.1 & F6)."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from app.config import settings
from app.core.models import Task, TaskOrigin, TaskType

SUPPORTED_CATALOG_SOURCE_MODES: tuple[str, ...] = ("csv", "google_sheets")
GOOGLE_SHEETS_READONLY_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
REQUIRED_CATALOG_COLUMNS: tuple[str, ...] = (
    "sku",
    "model_name",
    "specs_summary",
    "price_vnd",
    "status",
    "source_updated_at",
)

COMMERCIAL_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "sku",
    "model_name",
    "specs_summary",
    "price_vnd",
    "status",
    "warranty_note",
    "battery_test",
    "policy_version",
)

CATALOG_REQUIRED_AI_TASK_TYPES: tuple[str, ...] = (
    TaskType.GROUP_COMMENT.value,
    TaskType.GROUP_POST.value,
    TaskType.PAGE_POST.value,
)

# Confidential cost/supplier/PII columns from CitiLap internal tabs must NEVER enter CatalogSnapshot.
_SENSITIVE_CATALOG_HEADERS: frozenset[str] = frozenset({
    "nhà cung cấp",
    "serial",
    "giá mua",
    "phí vận chuyển",
    "tỷ giá",
    "giá nhập",
    "tracking tq",
    "lợi nhuận",
    "tiền cọc",
    "tiền cod",
    "điện thoại",
    "địa chỉ",
    "tên khách hàng",
    "__status_code",
})

# Vietnamese & CitiLap Google Sheet header aliases -> canonical CatalogAdapter columns.
_CATALOG_HEADER_ALIASES: dict[str, str] = {
    "id": "sku",
    "mã máy": "sku",
    "mã": "sku",
    "tên": "model_name",
    "tên máy": "model_name",
    "model": "model_name",
    "cấu hình": "specs_summary",
    "cấu hình máy": "specs_summary",
    "phân loại": "specs_summary",
    "dòng máy": "specs_summary",
    "giá bán": "price_vnd",
    "giá bán (vnd)": "price_vnd",
    "giá bán (triệu)": "price_vnd",
    "trạng thái": "status",
    "ngày nhập": "source_updated_at",
    "ngày cập nhật": "source_updated_at",
    "cập nhật": "source_updated_at",
    "bảo hành": "warranty_note",
    "ghi chú bán hàng": "warranty_note",
    "pin": "battery_test",
    "test pin": "battery_test",
    "ảnh": "image_urls",
    "ảnh máy": "image_urls",
    "link ảnh": "image_urls",
}

_STATUS_ALIASES: dict[str, str] = {
    "CON_HANG": "CON_HANG",
    "SẴN HÀNG": "CON_HANG",
    "CÒN HÀNG": "CON_HANG",
    "HET_HANG": "HET_HANG",
    "ĐÃ BÁN": "HET_HANG",
    "HẾT HÀNG": "HET_HANG",
    "HỦY": "HET_HANG",
    "BACK LẠI NCC": "HET_HANG",
    "DAT_COC": "DAT_COC",
    "ĐẶT CỌC": "DAT_COC",
    "GIỮ MÁY": "DAT_COC",
    "SAP_VE": "SAP_VE",
    "CHƯA VỀ": "SAP_VE",
    "SẮP VỀ": "SAP_VE",
    "CHỜ QC": "SAP_VE",
    "ĐANG SỬA": "SAP_VE",
}


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]+")


def _clean_catalog_text(raw: Any) -> str:
    cleaned = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFC", str(raw or "")))
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _normalize_header_name(raw_col: Any) -> str:
    norm = unicodedata.normalize("NFC", str(raw_col or "")).strip().lower()
    if not norm or norm in _SENSITIVE_CATALOG_HEADERS:
        return ""
    return _CATALOG_HEADER_ALIASES.get(norm, norm)


def _normalize_catalog_status(raw_status: Any) -> str:
    norm = unicodedata.normalize("NFC", str(raw_status or "")).strip().upper()
    return _STATUS_ALIASES.get(norm, norm)


def _parse_price_vnd(raw_price: Any) -> int:
    """Parse integer VND (e.g. '10500000', '21.500.000đ') or million shorthand ('8', '21,5', '21.5tr')."""
    if isinstance(raw_price, bool) or raw_price is None:
        raise ValueError("empty or boolean price_vnd")
    if isinstance(raw_price, int):
        if raw_price <= 0:
            raise ValueError("price_vnd <= 0")
        return raw_price * 1_000_000 if raw_price < 500 else raw_price

    text = unicodedata.normalize("NFC", str(raw_price)).strip()
    if not text:
        raise ValueError("empty price_vnd")

    low = re.sub(r"\s+", " ", text.lower()).strip()
    has_million_suffix = bool(re.search(r"(?:triệu|trieu|tr)\b", low))
    cleaned = re.sub(r"(?:vnđ|vnd|triệu|trieu|tr|đ)$", "", low).strip()
    compact = re.sub(r"[\s_]+", "", cleaned)

    if has_million_suffix:
        num = float(compact.replace(",", "."))
        price_vnd = int(round(num * 1_000_000))
    elif re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", compact):
        price_vnd = int(compact.replace(".", "").replace(",", ""))
    elif re.fullmatch(r"\d+", compact):
        val_int = int(compact)
        price_vnd = val_int * 1_000_000 if 1 <= val_int < 500 else val_int
    elif re.fullmatch(r"\d{1,3}[.,]\d{1,2}", compact):
        num = float(compact.replace(",", "."))
        if not (1.0 <= num < 500.0):
            raise ValueError(f"ambiguous decimal price_vnd: {raw_price!r}")
        price_vnd = int(round(num * 1_000_000))
    else:
        raise ValueError(f"invalid price_vnd format: {raw_price!r}")

    if price_vnd <= 0:
        raise ValueError("price_vnd <= 0")
    return price_vnd


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def task_has_catalog_metadata(task: Task) -> bool:
    """
    Return True if a task carries any catalog reference or snapshot metadata,
    including malformed or wrong-typed JSON (fail closed).
    """
    if task.catalog_snapshot_json is not None:
        return True

    raw_skus: Any = task.referenced_skus_json
    if raw_skus is None:
        return False
    if not isinstance(raw_skus, str):
        return True
    stripped = raw_skus.strip()
    if not stripped:
        return True
    try:
        parsed = json.loads(stripped)
    except Exception:
        return True
    if not isinstance(parsed, list):
        return True
    return len(parsed) > 0


def task_requires_catalog_validation(task: Task) -> bool:
    """
    Catalog pre-send validation is mandatory for:
    - All AI GROUP_COMMENT / GROUP_POST / PAGE_POST tasks (current generators all sell catalog items).
    - Any task carrying catalog metadata (referenced_skus_json or catalog_snapshot_json),
      including malformed or wrong-typed JSON.
    HUMAN tasks without catalog metadata remain exempt.
    """
    if task.origin == TaskOrigin.AI.value and task.type in CATALOG_REQUIRED_AI_TASK_TYPES:
        return True
    if task.origin == TaskOrigin.AI.value and task.type == TaskType.MESSENGER_SEND.value:
        try:
            if json.loads(task.payload_json or "{}").get("_ai_incoming", {}) != {}:
                return True
        except (ValueError, TypeError, AttributeError):
            return True
    return task_has_catalog_metadata(task)


class CatalogStatus(StrEnum):
    CON_HANG = "CON_HANG"
    HET_HANG = "HET_HANG"
    DAT_COC = "DAT_COC"
    SAP_VE = "SAP_VE"


@dataclass(frozen=True)
class CatalogItem:
    sku: str
    model_name: str
    specs_summary: str
    price_vnd: int
    status: str
    image_urls: list[str] = field(default_factory=list)
    warranty_note: str = ""
    battery_test: str | None = None
    source_updated_at: str = ""
    policy_version: str = "policy_v1.0"

    @property
    def version(self) -> str:
        """Stable across refreshes that leave the commercial facts unchanged."""
        data = json.dumps(self.commercial_fingerprint(), sort_keys=True).encode()
        return hashlib.sha256(data).hexdigest()[:12]

    def commercial_fingerprint(self) -> dict[str, Any]:
        """Fields verified by Pre-send Catalog Check (R3-03, R4-01, R4-02)."""
        return {
            "sku": self.sku,
            "model_name": self.model_name,
            "specs_summary": self.specs_summary,
            "price_vnd": self.price_vnd,
            "status": self.status,
            "warranty_note": self.warranty_note,
            "battery_test": self.battery_test,
            "policy_version": self.policy_version,
        }


@dataclass
class CatalogSnapshot:
    items_by_sku: dict[str, CatalogItem]
    warnings: list[str]
    fetched_at: datetime
    snapshot_version: str
    policy_version: str


def normalize_direct_image_url(url: str) -> str | None:
    """
    F6: Convert Google Drive preview links (`https://drive.google.com/file/d/<ID>/view...`)
    to direct download links (`https://drive.google.com/uc?export=download&id=<ID>`),
    and validate strict HTTPS URL format.
    """
    u = url.strip()
    if not u:
        return None
    if not u.startswith("https://"):
        return None
    m = re.match(r"^https://drive\.google\.com/file/d/([a-zA-Z0-9_-]+)", u)
    if m:
        file_id = m.group(1)
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    return u


def parse_catalog_rows(
    rows: list[dict[str, Any]],
    policy_version: str | None = None,
    fetched_at: datetime | None = None,
) -> CatalogSnapshot:
    """
    Validate each row according to 05-data-and-contracts.md §1.1:
    - sku: non-empty, unique -> duplicate or empty rows are dropped with warning
    - model_name: non-empty
    - specs_summary: non-empty
    - price_vnd: integer > 0
    - status: must be in CatalogStatus enum
    - image_urls: optional CSV of HTTPS URLs, max 4 images
    - source_updated_at: required timestamp string
    """
    pol_v = policy_version or settings.current_policy_version
    now = fetched_at or datetime.now(UTC)
    items: dict[str, CatalogItem] = {}
    warnings: list[str] = []

    valid_statuses = {s.value for s in CatalogStatus}

    for idx, row in enumerate(rows, start=1):
        sku = str(row.get("sku") or "").strip()
        if not sku:
            warnings.append(f"Row {idx}: Missing SKU -> dropped")
            continue
        if sku in items:
            warnings.append(f"Row {idx}: Duplicate SKU '{sku}' -> dropped")
            continue

        model_name = _clean_catalog_text(row.get("model_name"))
        if not model_name:
            warnings.append(f"Row {idx} ({sku}): Missing model_name -> dropped")
            continue

        specs_summary = _clean_catalog_text(row.get("specs_summary"))
        if not specs_summary:
            warnings.append(f"Row {idx} ({sku}): Missing specs_summary -> dropped")
            continue

        try:
            price_vnd = _parse_price_vnd(row.get("price_vnd"))
        except Exception:
            warnings.append(f"Row {idx} ({sku}): Invalid price_vnd '{row.get('price_vnd')}' -> dropped")
            continue

        status = _normalize_catalog_status(row.get("status"))
        if status not in valid_statuses:
            warnings.append(f"Row {idx} ({sku}): Invalid status '{status}' -> dropped")
            continue

        source_updated_at = str(row.get("source_updated_at") or "").strip()
        if not source_updated_at:
            warnings.append(f"Row {idx} ({sku}): Missing source_updated_at -> dropped")
            continue

        raw_images = str(row.get("image_urls") or "").strip()
        image_urls: list[str] = []
        if raw_images:
            for part in raw_images.split(","):
                norm = normalize_direct_image_url(part)
                if norm:
                    image_urls.append(norm)
                else:
                    warnings.append(f"Row {idx} ({sku}): Ignored invalid non-HTTPS image URL '{part}'")
            image_urls = image_urls[:4]

        warranty_note = _clean_catalog_text(row.get("warranty_note"))
        raw_battery = row.get("battery_test")
        cleaned_bat = _clean_catalog_text(raw_battery)
        battery_test = cleaned_bat if cleaned_bat else None

        items[sku] = CatalogItem(
            sku=sku,
            model_name=model_name,
            specs_summary=specs_summary,
            price_vnd=price_vnd,
            status=status,
            image_urls=image_urls,
            warranty_note=warranty_note,
            battery_test=battery_test,
            source_updated_at=source_updated_at,
            policy_version=pol_v,
        )

    digest_payload = json.dumps(
        {k: v.commercial_fingerprint() for k, v in sorted(items.items())},
        sort_keys=True,
    )
    snap_v = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()[:12]

    return CatalogSnapshot(
        items_by_sku=items,
        warnings=warnings,
        fetched_at=now,
        snapshot_version=snap_v,
        policy_version=pol_v,
    )


def validate_google_service_account_file(path: Path) -> dict[str, str]:
    """
    IMP-06/S1: Validate read-only Google Service Account JSON credential file before any Sheets request.
    Fails closed when file is missing, unreadable, malformed JSON, or lacks mandatory service_account fields.
    """
    if not str(path).strip() or not path.is_file():
        raise FileNotFoundError(f"Google service account JSON not found: {path}")
    try:
        raw_obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Malformed Google service account JSON at {path}: {exc}") from exc

    if not isinstance(raw_obj, dict):
        raise ValueError("Google service account JSON root must be an object")
    if raw_obj.get("type") != "service_account":
        raise ValueError(
            f"Invalid Google credential type {raw_obj.get('type')!r} (expected 'service_account')"
        )
    client_email = str(raw_obj.get("client_email") or "").strip()
    private_key = str(raw_obj.get("private_key") or "").strip()
    token_uri = str(raw_obj.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
    if not client_email or "@" not in client_email:
        raise ValueError("Google service account JSON missing valid 'client_email'")
    if not private_key or "PRIVATE KEY" not in private_key:
        raise ValueError("Google service account JSON missing valid 'private_key'")
    if not token_uri.startswith("https://"):
        raise ValueError("Google service account JSON missing valid HTTPS 'token_uri'")
    return {
        "type": "service_account",
        "client_email": client_email,
        "private_key": private_key,
        "token_uri": token_uri,
        "scope": GOOGLE_SHEETS_READONLY_SCOPE,
    }


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _mint_service_account_access_token(
    sa_info: dict[str, str],
    *,
    http_client: httpx.Client | None = None,
) -> tuple[str, float]:
    """Exchange a Google Service Account RS256 JWT for a short-lived read-only OAuth2 access token."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    private_key = serialization.load_pem_private_key(
        sa_info["private_key"].encode("utf-8"),
        password=None,
    )
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise ValueError("Google service account private_key must be an RSA key")

    now_i = int(time.time())
    header_b64 = _b64url_encode(
        json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(
            {
                "iss": sa_info["client_email"],
                "scope": sa_info["scope"],
                "aud": sa_info["token_uri"],
                "iat": now_i,
                "exp": now_i + 3600,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"

    form_data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }
    if http_client is not None:
        resp = http_client.post(sa_info["token_uri"], data=form_data)
        resp.raise_for_status()
        tok_data = resp.json()
    else:
        with httpx.Client(timeout=15.0, trust_env=False) as client:
            resp = client.post(sa_info["token_uri"], data=form_data)
            resp.raise_for_status()
            tok_data = resp.json()

    access_token = str(tok_data.get("access_token") or "").strip()
    if not access_token:
        raise ValueError("Google OAuth2 response missing 'access_token'")
    expires_in = int(tok_data.get("expires_in") or 3600)
    return access_token, time.time() + max(60, expires_in - 60)


def parse_google_sheets_values_payload(
    payload: Any,
    *,
    import_price_markup_vnd: int = 0,
) -> list[dict[str, Any]]:
    """
    IMP-06/S1: Convert Google Sheets API v4 `spreadsheets.values.get` payload
    (`{"range": ..., "majorDimension": "ROWS", "values": [[header...], [row1...]]}` or a 2D list)
    into row dicts suitable for `parse_catalog_rows`.
    Fails closed when payload is malformed, empty, or missing required header columns.
    """
    if isinstance(payload, dict):
        major_dim = str(payload.get("majorDimension") or "ROWS").strip().upper()
        if major_dim != "ROWS":
            raise ValueError(f"Unsupported Google Sheets majorDimension: {major_dim!r}")
        values = payload.get("values")
    elif isinstance(payload, list):
        values = payload
    else:
        raise ValueError(
            f"Invalid Google Sheets payload type: {type(payload).__name__} (expected dict or 2D list)"
        )

    if not isinstance(values, list) or len(values) < 2:
        raise ValueError("Google Sheets values must contain at least a header row and 1 data row")

    raw_header = values[0]
    if not isinstance(raw_header, list) or not raw_header:
        raise ValueError("Google Sheets header row is empty or not a list")

    headers = [_normalize_header_name(col) for col in raw_header]
    import_price_col_idx: int | None = None
    if import_price_markup_vnd > 0:
        for idx, raw_col in enumerate(raw_header):
            if unicodedata.normalize("NFC", str(raw_col or "")).strip().lower() == "giá nhập":
                import_price_col_idx = idx
                break

    can_derive_price = import_price_markup_vnd > 0 and import_price_col_idx is not None
    missing_cols = [
        col
        for col in REQUIRED_CATALOG_COLUMNS
        if col not in headers and not (col == "price_vnd" and can_derive_price)
    ]
    if missing_cols:
        raise ValueError(f"Google Sheets missing required columns: {missing_cols}")

    row_dicts: list[dict[str, Any]] = []
    for raw_row in values[1:]:
        if not isinstance(raw_row, list):
            raise ValueError("Google Sheets data row must be a list")
        if all(str(cell or "").strip() == "" for cell in raw_row):
            continue
        item_row: dict[str, Any] = {}
        for col_idx, col_name in enumerate(headers):
            if not col_name:
                continue
            cell_val = raw_row[col_idx] if col_idx < len(raw_row) else ""
            if col_name not in item_row or str(item_row[col_name] or "").strip() == "":
                item_row[col_name] = cell_val

        # Never expose Giá nhập; only derive Giá bán = Giá nhập + markup when Giá bán is absent.
        if can_derive_price and str(item_row.get("price_vnd") or "").strip() == "":
            assert import_price_col_idx is not None
            raw_imp = (
                raw_row[import_price_col_idx] if import_price_col_idx < len(raw_row) else ""
            )
            if str(raw_imp or "").strip():
                try:
                    item_row["price_vnd"] = _parse_price_vnd(raw_imp) + int(
                        import_price_markup_vnd
                    )
                except ValueError:
                    item_row["price_vnd"] = ""

        row_dicts.append(item_row)

    if not row_dicts:
        raise ValueError("Google Sheets contains 0 non-empty catalog rows")
    return row_dicts


class CatalogAdapter:
    """
    Single source of truth adapter for Laptop Catalog (05-data-and-contracts.md §1.1 & IMP-06/S1).
    - Supported `source_mode`: `"csv"` (local CSV) or `"google_sheets"` (read-only Google Sheets v4).
    - Fail-closed when `source_mode == "google_sheets"`: NEVER falls back to local sample CSV when
      Google Sheets credentials, spreadsheet ID, HTTP fetch, or schema validation fails.
    - Cache TTL: 5 minutes (300s)
    - Stale threshold: 30 minutes (1800s) -> blocks commercial price/stock assertions if stale
    - Only `status == CON_HANG` is eligible for selling/quoting (`DAT_COC`, `SAP_VE`, `HET_HANG` are blocked).
    """

    def __init__(
        self,
        csv_path: str | Path | None = None,
        cache_ttl_seconds: int | None = None,
        stale_seconds: int | None = None,
        policy_version: str | None = None,
        *,
        source_mode: str | None = None,
        spreadsheet_id: str | None = None,
        sheets_range: str | None = None,
        service_account_json_path: str | Path | None = None,
        sheets_fetcher: Callable[[str, str, Path], Any] | None = None,
        sheets_http_client: httpx.Client | None = None,
        sheets_access_token: str | None = None,
        import_price_markup_vnd: int | None = None,
    ):
        raw_csv_path = settings.catalog_local_csv_path if csv_path is None else csv_path
        self.csv_path = Path(raw_csv_path)
        raw_mode = settings.catalog_source_mode if source_mode is None else source_mode
        self.source_mode = str(raw_mode or "").strip().lower()
        self.spreadsheet_id = (
            settings.google_sheets_spreadsheet_id if spreadsheet_id is None else spreadsheet_id
        ).strip()
        self.sheets_range = (
            settings.google_sheets_range if sheets_range is None else sheets_range
        ).strip()
        raw_sa_path = (
            settings.google_service_account_json_path
            if service_account_json_path is None
            else service_account_json_path
        )
        self.service_account_json_path = Path(raw_sa_path)
        self.sheets_fetcher = sheets_fetcher
        self.sheets_http_client = sheets_http_client
        self.sheets_access_token = sheets_access_token
        self.import_price_markup_vnd = max(
            0,
            int(
                settings.catalog_import_price_markup_vnd
                if import_price_markup_vnd is None
                else import_price_markup_vnd
            ),
        )
        self._oauth_token: str | None = None
        self._oauth_token_expires_at: float = 0.0
        self.cache_ttl_seconds = (
            cache_ttl_seconds if cache_ttl_seconds is not None else settings.catalog_cache_ttl_seconds
        )
        self.stale_seconds = (
            stale_seconds if stale_seconds is not None else settings.catalog_stale_seconds
        )
        self.policy_version = policy_version or settings.current_policy_version
        self._refresh_lock = threading.Lock()
        self._snapshot: CatalogSnapshot | None = None
        self._last_refresh_error: str | None = None
        self._last_refresh_error_at: datetime | None = None

    @property
    def last_refresh_error(self) -> str | None:
        return self._last_refresh_error

    def reload_from_settings(self) -> None:
        """Re-read live catalog settings (`sheets_range`, `source_mode`, etc.) and clear cached snapshot."""
        self.csv_path = Path(settings.catalog_local_csv_path)
        self.source_mode = str(settings.catalog_source_mode or "").strip().lower()
        self.spreadsheet_id = (settings.google_sheets_spreadsheet_id or "").strip()
        self.sheets_range = (settings.google_sheets_range or "").strip()
        self.service_account_json_path = Path(settings.google_service_account_json_path)
        self.import_price_markup_vnd = max(0, int(settings.catalog_import_price_markup_vnd))
        self.cache_ttl_seconds = settings.catalog_cache_ttl_seconds
        self.stale_seconds = settings.catalog_stale_seconds
        self.policy_version = settings.current_policy_version
        self._oauth_token = None
        self._oauth_token_expires_at = 0.0
        self._snapshot = None
        self._last_refresh_error = None
        self._last_refresh_error_at = None

    def load_from_csv(self, now: datetime | None = None) -> CatalogSnapshot:
        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        try:
            if not str(self.csv_path).strip() or not self.csv_path.is_file():
                raise FileNotFoundError(f"Catalog CSV not found: {self.csv_path}")
            text_content = self.csv_path.read_text(encoding="utf-8")
            reader = csv.DictReader(io.StringIO(text_content))
            rows = list(reader)
            snap = parse_catalog_rows(rows, policy_version=self.policy_version, fetched_at=ts)
        except Exception as exc:
            self._last_refresh_error = f"{type(exc).__name__}: {exc}"
            self._last_refresh_error_at = ts
            raise
        self._snapshot = snap
        self._last_refresh_error = None
        self._last_refresh_error_at = None
        return self._snapshot

    def load_from_google_sheets(self, now: datetime | None = None) -> CatalogSnapshot:
        """
        IMP-06/S1: Read-only Google Sheets v4 loader (`spreadsheets.readonly`).
        Fails closed when spreadsheet_id, range, service account JSON, or response is missing/invalid;
        NEVER falls back to local sample CSV.
        """
        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        try:
            if not self.spreadsheet_id or self.spreadsheet_id == "your_spreadsheet_id_here":
                raise ValueError("Google Sheets spreadsheet_id is not configured")
            if not self.sheets_range:
                raise ValueError("Google Sheets range is not configured")

            # Always validate service account credential file unless an explicit mock sheets_fetcher is injected
            if self.sheets_fetcher is not None:
                raw_payload = self.sheets_fetcher(
                    self.spreadsheet_id,
                    self.sheets_range,
                    self.service_account_json_path,
                )
            else:
                sa_info = validate_google_service_account_file(self.service_account_json_path)
                encoded_range = quote(self.sheets_range, safe="")
                endpoint = (
                    f"https://sheets.googleapis.com/v4/spreadsheets/{quote(self.spreadsheet_id, safe='')}"
                    f"/values/{encoded_range}"
                )
                headers: dict[str, str] = {
                    "Accept": "application/json",
                    "X-Goog-Api-Readonly-Scope": sa_info["scope"],
                }
                if self.sheets_access_token and self.sheets_access_token.strip():
                    headers["Authorization"] = f"Bearer {self.sheets_access_token.strip()}"
                elif self.sheets_http_client is None:
                    if not self._oauth_token or time.time() >= self._oauth_token_expires_at:
                        self._oauth_token, self._oauth_token_expires_at = (
                            _mint_service_account_access_token(sa_info)
                        )
                    headers["Authorization"] = f"Bearer {self._oauth_token}"

                if self.sheets_http_client is not None:
                    resp = self.sheets_http_client.get(endpoint, headers=headers)
                    resp.raise_for_status()
                    raw_payload = resp.json()
                else:
                    with httpx.Client(timeout=15.0, trust_env=False) as client:
                        resp = client.get(endpoint, headers=headers)
                        resp.raise_for_status()
                        raw_payload = resp.json()

            if isinstance(raw_payload, list) and raw_payload and isinstance(raw_payload[0], dict):
                rows = raw_payload
            else:
                rows = parse_google_sheets_values_payload(
                    raw_payload,
                    import_price_markup_vnd=self.import_price_markup_vnd,
                )

            snap = parse_catalog_rows(rows, policy_version=self.policy_version, fetched_at=ts)
            if not snap.items_by_sku:
                raise ValueError("Google Sheets returned 0 valid catalog SKUs after row validation")
        except Exception as exc:
            self._last_refresh_error = f"{type(exc).__name__}: {exc}"
            self._last_refresh_error_at = ts
            raise

        self._snapshot = snap
        self._last_refresh_error = None
        self._last_refresh_error_at = None
        return self._snapshot

    def load_from_source(self, now: datetime | None = None) -> CatalogSnapshot:
        """Dispatch to the configured catalog source (`csv` or `google_sheets`) with zero silent fallback."""
        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        if self.source_mode == "csv":
            return self.load_from_csv(now=ts)
        if self.source_mode == "google_sheets":
            return self.load_from_google_sheets(now=ts)
        err = ValueError(
            f"Unsupported catalog_source_mode {self.source_mode!r}; must be one of {SUPPORTED_CATALOG_SOURCE_MODES}"
        )
        self._last_refresh_error = f"{type(err).__name__}: {err}"
        self._last_refresh_error_at = ts
        raise err

    def set_snapshot_from_rows(
        self,
        rows: list[dict[str, Any]],
        policy_version: str | None = None,
        fetched_at: datetime | None = None,
    ) -> CatalogSnapshot:
        pol = policy_version or self.policy_version
        self.policy_version = pol
        ts = _as_utc(fetched_at) if fetched_at is not None else datetime.now(UTC)
        self._snapshot = parse_catalog_rows(rows, policy_version=pol, fetched_at=ts)
        self._last_refresh_error = None
        self._last_refresh_error_at = None
        return self._snapshot

    def get_snapshot(self, now: datetime | None = None, force_refresh: bool = False) -> CatalogSnapshot:
        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        with self._refresh_lock:
            return self._refresh_if_needed(ts, force_refresh)

    def _refresh_if_needed(self, ts: datetime, force_refresh: bool) -> CatalogSnapshot:
        needs_refresh = (
            force_refresh
            or self._snapshot is None
            or self._last_refresh_error is not None
            or (ts - _as_utc(self._snapshot.fetched_at)) > timedelta(seconds=self.cache_ttl_seconds)
        )
        if needs_refresh:
            try:
                snap = self.load_from_source(now=ts)
                self._snapshot = snap
                self._last_refresh_error = None
                self._last_refresh_error_at = None
                return snap
            except Exception as exc:
                self._last_refresh_error = f"{type(exc).__name__}: {exc}"
                self._last_refresh_error_at = ts
                if self._snapshot is not None:
                    return self._snapshot
                raise
        assert self._snapshot is not None
        return self._snapshot

    def prepare_snapshot(
        self,
        now: datetime | None = None,
        force_refresh: bool = False,
    ) -> CatalogSnapshot | None:
        """
        Refresh catalog snapshot from source if needed without raising on source failure.
        Call BEFORE acquiring DB row locks so gate validation stays pure in-memory.
        """
        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        try:
            return self.get_snapshot(now=ts, force_refresh=force_refresh)
        except Exception as exc:
            if self._last_refresh_error is None:
                self._last_refresh_error = f"{type(exc).__name__}: {exc}"
                self._last_refresh_error_at = ts
            return self._snapshot

    def is_stale(self, now: datetime | None = None) -> bool:
        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        if self._snapshot is None:
            return True
        if self._last_refresh_error is not None:
            return True
        return (ts - _as_utc(self._snapshot.fetched_at)) > timedelta(seconds=self.stale_seconds)

    def get_sellable_items(
        self,
        budget_vnd: int | None = None,
        keyword: str | None = None,
        limit: int = 8,
        now: datetime | None = None,
    ) -> list[CatalogItem]:
        """
        Return ONLY items where `status == CON_HANG` (DAT_COC, SAP_VE, HET_HANG are strictly excluded).
        """
        snap = self.prepare_snapshot(now=now)
        if snap is None or self.is_stale(now=now):
            return []

        sellable = [
            item
            for item in snap.items_by_sku.values()
            if item.status == CatalogStatus.CON_HANG.value
        ]

        if keyword:
            kw = keyword.lower()
            filtered = [
                it
                for it in sellable
                if kw in it.model_name.lower() or kw in it.specs_summary.lower()
            ]
            if filtered:
                sellable = filtered

        if budget_vnd and budget_vnd > 0:
            # Sort by closeness to customer budget while preferring items <= budget + 1.5M
            sellable.sort(key=lambda it: abs(it.price_vnd - budget_vnd))
        else:
            sellable.sort(key=lambda it: it.price_vnd)

        return sellable[:limit]

    def search_sellable_items_for_query(
        self,
        query_text: str,
        *,
        budget_vnd: int | None = None,
        limit: int = 12,
        now: datetime | None = None,
    ) -> list[CatalogItem]:
        """
        Rank all `CON_HANG` items against the customer's exact model/year/spec/use-case query
        BEFORE slicing to `limit`, and deduplicate identical `(model_name, price_vnd)` variants so
        the AI always receives the most relevant distinct models (not just the cheapest 8 laptops).
        """
        import unicodedata

        def _fold(txt: str) -> str:
            raw = unicodedata.normalize("NFD", (txt or "").lower())
            no_m = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn")
            return no_m.replace("đ", "d")

        all_sellable = self.get_sellable_items(limit=500, now=now)
        if not all_sellable:
            return []

        folded_q = _fold(query_text)
        stop_words = {
            "con", "khong", "ko", "ma", "ban", "shop", "gia", "bao", "nhieu", "bn",
            "em", "anh", "chi", "minh", "ban", "tim", "can", "mua", "laptop", "may",
            "chiec", "the", "loai", "nao", "tu", "van", "cho", "hoi", "voi", "nha",
            "nhe", "vay", "gi", "dau", "a", "ah", "oi", "co", "san", "hang", "khong",
            "duoc", "dc", "ko", "nhung", "cac", "mau", "giup", "toi", "gui", "xem",
        }
        raw_tokens = [t for t in re.findall(r"[a-z0-9]{2,}", folded_q) if t not in stop_words]
        year_tokens = {t for t in raw_tokens if re.fullmatch(r"20[1-2][0-9]", t)}
        query_tokens = [t for t in raw_tokens if t not in year_tokens]

        boost_groups: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
            (("y7000", "y7000p", "r7000", "r7000p", "r9000", "r9000p", "legion"), ("legion", "y7000", "r7000", "r9000")),
            (("gaming", "game", "do hoa", "render", "cad", "revit", "3d", "adobe", "premiere"), ("rtx", "gtx", "legion", "rog", "nitro", "tuf", "zephyrus")),
            (("van phong", "sinh vien", "ke toan", "mong nhe", "ultrabook", "hoc tap"), ("thinkpad", "latitude", "matebook", "magicbook", "inspiron", "pavilion", "zenbook", "elitebook")),
            (("phim so", "ke toan"), ("phim so", "15.6", "16")),
            (("macbook", "mac"), ("macbook", "air", "pro", "m1", "m2", "m3")),
        ]
        active_boosts: list[tuple[str, ...]] = [
            targets
            for triggers, targets in boost_groups
            if any(tr in folded_q for tr in triggers)
        ]

        def _rank_key(it: CatalogItem) -> tuple[int, int, int, str]:
            hay = _fold(f"{it.model_name} {it.specs_summary} {it.sku}")
            hay_tokens = set(re.findall(r"[a-z0-9]{2,}", hay))
            score = 0
            for tok in query_tokens:
                has_digit = any(c.isdigit() for c in tok)
                has_alpha = any(c.isalpha() for c in tok)
                is_model_code = has_digit and has_alpha
                if tok in hay_tokens:
                    score += 30 if is_model_code else (18 if has_digit else 10)
                elif tok in hay:
                    score += 12 if is_model_code else (8 if has_digit else 5)
            for yt in year_tokens:
                if yt in hay_tokens or yt in hay:
                    score += 20
                else:
                    other_years = [y for y in hay_tokens if re.fullmatch(r"20[1-2][0-9]", y)]
                    if other_years:
                        score -= 4
            for targets in active_boosts:
                if any(tgt in hay for tgt in targets):
                    score += 6
            dist = abs(it.price_vnd - budget_vnd) if (budget_vnd and budget_vnd > 0) else it.price_vnd
            return (-score, dist, it.price_vnd, it.sku)

        ranked = sorted(all_sellable, key=_rank_key)
        deduped: list[CatalogItem] = []
        seen_sigs: set[tuple[str, int]] = set()
        for it in ranked:
            sig = (_fold(it.model_name).strip(), int(it.price_vnd))
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            deduped.append(it)
            if len(deduped) >= max(1, int(limit)):
                break
        return deduped

    def get_all_distinct_sellable_items(
        self,
        *,
        max_items: int = 250,
        now: datetime | None = None,
    ) -> list[CatalogItem]:
        """
        Return ALL `CON_HANG` catalog items without keyword/budget pre-filtering so an
        autonomous LLM (`9Router` / Cloud AI) can inspect the entire live stock itself.
        Deduplicates exact `(model_name, specs_summary, price_vnd)` repeats to keep prompts lean.
        """
        snap = self.prepare_snapshot(now=now)
        if snap is None or self.is_stale(now=now):
            return []
        sellable = [
            it
            for it in snap.items_by_sku.values()
            if it.status == CatalogStatus.CON_HANG.value
        ]
        sellable.sort(key=lambda it: (it.price_vnd, it.model_name.lower(), it.sku))
        distinct: list[CatalogItem] = []
        seen: set[tuple[str, str, int]] = set()
        for it in sellable:
            sig = (it.model_name.strip().lower(), it.specs_summary.strip().lower(), int(it.price_vnd))
            if sig in seen:
                continue
            seen.add(sig)
            distinct.append(it)
            if len(distinct) >= max(1, int(max_items)):
                break
        return distinct

    def get_all_distinct_consultation_items(
        self,
        *,
        max_items: int = 300,
        now: datetime | None = None,
    ) -> list[CatalogItem]:
        """
        Return distinct `CON_HANG` (in-stock) and `SAP_VE` (incoming) catalog items
        sorted with `CON_HANG` first, so autonomous AI sales chat can recommend
        ready stock or pre-order incoming units naturally without rigid filtering.
        """
        snap = self.prepare_snapshot(now=now)
        if snap is None or self.is_stale(now=now):
            return []
        consultable = [
            it
            for it in snap.items_by_sku.values()
            if it.status in (CatalogStatus.CON_HANG.value, CatalogStatus.SAP_VE.value)
        ]
        consultable.sort(
            key=lambda it: (
                0 if it.status == CatalogStatus.CON_HANG.value else 1,
                it.price_vnd,
                it.model_name.lower(),
                it.sku,
            )
        )
        distinct: list[CatalogItem] = []
        seen: set[tuple[str, str, int, str]] = set()
        for it in consultable:
            sig = (
                it.model_name.strip().lower(),
                it.specs_summary.strip().lower(),
                int(it.price_vnd),
                it.status,
            )
            if sig in seen:
                continue
            seen.add(sig)
            distinct.append(it)
            if len(distinct) >= max(1, int(max_items)):
                break
        return distinct

    def verify_pre_send(
        self,
        referenced_skus: Any,
        original_snapshot_map: Any,
        expected_policy_version: str | None = None,
        now: datetime | None = None,
        *,
        allow_refresh: bool = True,
    ) -> tuple[bool, str | None]:
        """
        05-data-and-contracts.md §1.1 & 06-ai-and-chat-learning.md §2 (Cases 7 & 8):
        Pre-send Catalog Check (strict fail-closed):
        1. referenced_skus must be a non-empty list of valid canonical SKU strings,
           and original_snapshot_map must be a dict mapping every referenced SKU to a complete fingerprint.
        2. Source refresh failure or missing/expired (> 30m) snapshot returns BLOCKED_CATALOG_STALE
           instead of raising or falling back to stale/sample data.
        3. Policy version must match expected_policy_version.
        4. Every referenced SKU must exist in the latest snapshot, have `status == CON_HANG`,
           and match all rendered commercial fingerprint fields (`sku`, `model_name`, `specs_summary`,
           `price_vnd`, `status`, `warranty_note`, `battery_test`, `policy_version`).
        """
        if not isinstance(referenced_skus, list) or len(referenced_skus) == 0:
            return False, "BLOCKED_CATALOG_INVALID:empty_or_invalid_referenced_skus"

        cleaned_skus: list[str] = []
        for raw_sku in referenced_skus:
            if not isinstance(raw_sku, str) or not raw_sku.strip():
                return False, f"BLOCKED_CATALOG_INVALID:invalid_sku({raw_sku!r})"
            if raw_sku != raw_sku.strip():
                return False, f"BLOCKED_CATALOG_INVALID:non_canonical_sku({raw_sku!r})"
            cleaned_skus.append(raw_sku)

        if not isinstance(original_snapshot_map, dict):
            return False, "BLOCKED_CATALOG_INVALID:snapshot_map_not_object"

        ts = _as_utc(now) if now is not None else datetime.now(UTC)
        snap = self.prepare_snapshot(now=ts) if allow_refresh else self._snapshot

        if self._last_refresh_error is not None:
            return False, f"BLOCKED_CATALOG_STALE:refresh_failed:{self._last_refresh_error}"
        if snap is None:
            return False, "BLOCKED_CATALOG_STALE:snapshot_missing"
        if self.is_stale(now=ts):
            return False, "BLOCKED_CATALOG_STALE"

        pol_v = expected_policy_version or self.policy_version
        if not pol_v.strip():
            return False, "BLOCKED_CATALOG_INVALID:missing_policy_version"
        if snap.policy_version != pol_v:
            return False, f"BLOCKED_CATALOG_CHANGED:policy_version({snap.policy_version}!={pol_v})"

        for sku in cleaned_skus:
            current_item = snap.items_by_sku.get(sku)
            if current_item is None:
                return False, f"BLOCKED_CATALOG_CHANGED:sku_missing({sku})"

            if current_item.status != CatalogStatus.CON_HANG.value:
                return False, f"BLOCKED_CATALOG_CHANGED:status_not_con_hang({sku}={current_item.status})"

            if sku not in original_snapshot_map:
                return False, f"BLOCKED_CATALOG_INVALID:missing_fingerprint({sku})"

            orig = original_snapshot_map.get(sku)
            if not isinstance(orig, dict):
                return False, f"BLOCKED_CATALOG_INVALID:invalid_fingerprint_type({sku})"

            cur_fp = current_item.commercial_fingerprint()
            for field_name in COMMERCIAL_FINGERPRINT_FIELDS:
                if field_name not in orig:
                    return False, f"BLOCKED_CATALOG_INVALID:missing_fingerprint_field({sku}.{field_name})"
                orig_val = orig[field_name]
                cur_val = cur_fp[field_name]
                if type(orig_val) is not type(cur_val) or orig_val != cur_val:
                    return (
                        False,
                        f"BLOCKED_CATALOG_CHANGED:{sku}.{field_name}({orig_val}->{cur_val})",
                    )

        return True, None

    def make_task_validator(
        self,
        now: datetime | None = None,
        *,
        force_refresh: bool = False,
        task: Task | None = None,
    ) -> Callable[[Task], tuple[bool, str | None]]:
        """
        Prepare catalog data up front (before DB row locks) and return a pure in-memory closure
        compatible with `authorize_dispatch(..., pre_send_catalog_validator=...)`.
        """
        prepare_ts = _as_utc(now) if now is not None else datetime.now(UTC)
        if force_refresh or task is None or task_requires_catalog_validation(task):
            # An AI quote can be older than its task. Read the source again before the dispatch gate.
            ai_chat = task is not None and task.origin == TaskOrigin.AI.value and task.type == TaskType.MESSENGER_SEND.value
            self.prepare_snapshot(now=prepare_ts, force_refresh=force_refresh or ai_chat)

        def _validate(task: Task) -> tuple[bool, str | None]:
            if not task_requires_catalog_validation(task):
                return True, None

            if task.origin == TaskOrigin.AI.value and task.type == TaskType.MESSENGER_SEND.value:
                try:
                    incoming = json.loads(task.payload_json or "{}").get("_ai_incoming", {})
                except (ValueError, TypeError, AttributeError):
                    return False, "BLOCKED_CATALOG_INVALID:task_payload"
                if not isinstance(incoming, dict):
                    return False, "BLOCKED_CATALOG_INVALID:incoming_versions"
                for sku, version in incoming.items():
                    if self._snapshot is None or self.is_stale(now=now):
                        return False, "BLOCKED_CATALOG_STALE"
                    item = self._snapshot.items_by_sku.get(sku)
                    if not item or item.status != CatalogStatus.SAP_VE.value or item.version != version:
                        return False, f"BLOCKED_CATALOG_CHANGED:{sku}.incoming"
                if incoming and not task_has_catalog_metadata(task):
                    return True, None

            raw_skus: Any = task.referenced_skus_json
            if not isinstance(raw_skus, str) or not raw_skus.strip():
                return False, "BLOCKED_CATALOG_INVALID:missing_referenced_skus_json"
            try:
                skus = json.loads(raw_skus)
            except Exception as exc:
                return False, f"BLOCKED_CATALOG_INVALID:malformed_referenced_skus_json({type(exc).__name__})"

            if not isinstance(skus, list):
                return False, f"BLOCKED_CATALOG_INVALID:referenced_skus_not_list({type(skus).__name__})"
            if len(skus) == 0:
                return False, "BLOCKED_CATALOG_INVALID:empty_referenced_skus"

            raw_snap: Any = task.catalog_snapshot_json
            if not isinstance(raw_snap, str) or not raw_snap.strip():
                return False, "BLOCKED_CATALOG_INVALID:missing_catalog_snapshot_json"
            try:
                orig_map = json.loads(raw_snap)
            except Exception as exc:
                return False, f"BLOCKED_CATALOG_INVALID:malformed_catalog_snapshot_json({type(exc).__name__})"

            if not isinstance(orig_map, dict):
                return False, f"BLOCKED_CATALOG_INVALID:catalog_snapshot_not_object({type(orig_map).__name__})"
            if len(orig_map) == 0:
                return False, "BLOCKED_CATALOG_INVALID:empty_catalog_snapshot_map"

            check_ts = _as_utc(now) if now is not None else datetime.now(UTC)
            return self.verify_pre_send(
                referenced_skus=skus,
                original_snapshot_map=orig_map,
                expected_policy_version=task.expected_policy_v,
                now=check_ts,
                allow_refresh=False,
            )

        return _validate
