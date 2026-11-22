"""F6: Image Downloader, MIME & Size Validator (<= 10MB), SSRF Guard, and Local SKU Media Cache."""
from __future__ import annotations

import hashlib
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from app.catalog.adapter import normalize_direct_image_url
from app.config import settings

ALLOWED_IMAGE_MIMES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB per 05-data-and-contracts.md §1.1 & NFR-01
MAX_REDIRECT_HOPS = 5
DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 15.0

REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

# Blocked local/internal hostnames for SSRF protection (NFR-01 / IMP-04)
BLOCKED_HOSTS = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "169.254.169.254",
    "host.docker.internal",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
}

_NAT64_WELL_KNOWN_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class _MediaFetchError(Exception):
    """Internal error carrying a concise reason code for media fetch failures."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class CachedMediaFile:
    sku: str
    source_url: str
    normalized_url: str
    local_path: Path
    mime_type: str
    size_bytes: int


def _is_global_ip(ip: IPAddress) -> bool:
    """
    Allow ONLY globally routable unicast IPs using stdlib `ipaddress`.
    Blocks loopback, private, link-local, CGNAT/shared, multicast, reserved,
    unspecified, IPv4-mapped IPv6 (`::ffff:...`), and non-global 6to4/Teredo/NAT64.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return False
        if ip.sixtofour is not None and not _is_global_ip(ip.sixtofour):
            return False
        if ip.teredo is not None:
            server, client = ip.teredo
            if not _is_global_ip(server) or not _is_global_ip(client):
                return False
        if ip in _NAT64_WELL_KNOWN_NETWORK:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if not _is_global_ip(embedded_v4):
                return False

    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _looks_like_nonstandard_ip_host(host: str) -> bool:
    """Reject non-canonical numeric/octal/hex/short IPv4 forms (e.g. 127.1, 2130706433, 0177.0.0.1)."""
    labels = host.split(".")
    if not labels:
        return False
    last = labels[-1]
    if last.isdigit():
        return True
    if last.startswith("0x") and len(last) > 2 and all(c in "0123456789abcdef" for c in last[2:]):
        return True
    return False


def _parse_and_validate_https_url(url: str) -> tuple[bool, str, str]:
    """
    Strictly parse and validate an external HTTPS URL (NFR-01 / IMP-04).
    Returns `(is_safe, normalized_url_or_reason, ascii_host)`.
    """
    if not isinstance(url, str):
        return False, "INVALID_OR_NON_HTTPS_URL", ""
    raw = url.strip()
    if not raw:
        return False, "INVALID_OR_NON_HTTPS_URL", ""
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        return False, "INVALID_URL_CHARACTERS", ""

    try:
        raw_parsed = urlsplit(raw)
    except ValueError:
        return False, "INVALID_URL_SYNTAX", ""
    if not raw_parsed.scheme:
        return False, "INVALID_OR_NON_HTTPS_URL", ""
    if raw_parsed.scheme != "https":
        return False, "SCHEME_NOT_HTTPS", ""

    try:
        norm = normalize_direct_image_url(raw)
    except ValueError:
        return False, "INVALID_URL_SYNTAX", ""
    if not norm:
        return False, "INVALID_OR_NON_HTTPS_URL", ""

    try:
        parsed = urlsplit(norm)
    except ValueError:
        return False, "INVALID_URL_SYNTAX", ""
    if parsed.scheme != "https":
        return False, "SCHEME_NOT_HTTPS", ""
    if not parsed.netloc:
        return False, "INVALID_URL_NO_HOST", ""
    if "\\" in parsed.netloc:
        return False, "INVALID_URL_AUTHORITY", ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False, "URL_USERINFO_NOT_ALLOWED", ""
    if parsed.netloc.endswith(":"):
        return False, "INVALID_URL_PORT", ""

    try:
        port = parsed.port
    except ValueError:
        return False, "INVALID_URL_PORT", ""
    if port is not None and port != 443:
        return False, f"DISALLOWED_URL_PORT:{port}", ""

    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or ".." in raw_host:
        return False, f"SSRF_BLOCKED_HOST:{raw_host}", ""

    host_no_dot = raw_host.rstrip(".")
    if not host_no_dot:
        return False, f"SSRF_BLOCKED_HOST:{raw_host}", ""

    if (
        host_no_dot in BLOCKED_HOSTS
        or host_no_dot.endswith(".localhost")
        or host_no_dot.endswith(".local")
        or host_no_dot.endswith(".internal")
    ):
        return False, f"SSRF_BLOCKED_HOST:{host_no_dot}", ""

    has_brackets = "[" in parsed.netloc or "]" in parsed.netloc
    try:
        ip = ipaddress.ip_address(host_no_dot)
    except ValueError:
        if has_brackets:
            return False, f"INVALID_URL_HOST:{host_no_dot}", ""
        if _looks_like_nonstandard_ip_host(host_no_dot):
            return False, f"SSRF_BLOCKED_NONSTANDARD_IP:{host_no_dot}", ""
        try:
            host_ascii = host_no_dot.encode("idna").decode("ascii")
        except UnicodeError:
            return False, f"INVALID_URL_HOST:{host_no_dot}", ""
        if not host_ascii or host_ascii in BLOCKED_HOSTS:
            return False, f"SSRF_BLOCKED_HOST:{host_ascii}", ""
        return True, norm, host_ascii

    if has_brackets and isinstance(ip, ipaddress.IPv4Address):
        return False, f"INVALID_URL_HOST:{host_no_dot}", ""
    if not _is_global_ip(ip):
        return False, f"SSRF_BLOCKED_IP:{ip.compressed}", ""
    return True, norm, ip.compressed


def is_safe_external_https_url(url: str) -> tuple[bool, str]:
    """NFR-01 / IMP-04: Enforce strict HTTPS URL syntax and block non-global/local targets."""
    ok, norm_or_reason, _ = _parse_and_validate_https_url(url)
    return ok, norm_or_reason


def resolve_and_validate_host_ips(
    host: str,
    port: int = 443,
    *,
    dns_resolver: Callable[..., Any] | None = None,
) -> tuple[bool, list[str], str]:
    """
    Resolve host via DNS (or validate literal IP) and fail closed unless at least one
    address is returned and EVERY resolved address is globally routable.
    """
    clean_host = host.strip().lower().rstrip(".")
    if not clean_host or "%" in clean_host:
        return False, [], f"SSRF_BLOCKED_HOST:{host}"

    literal_ip: IPAddress | None
    try:
        literal_ip = ipaddress.ip_address(clean_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_global_ip(literal_ip):
            return False, [], f"SSRF_BLOCKED_IP:{literal_ip.compressed}"
        return True, [literal_ip.compressed], "OK"

    resolver = dns_resolver if dns_resolver is not None else socket.getaddrinfo
    try:
        infos = resolver(clean_host, port, 0, socket.SOCK_STREAM)
    except Exception as exc:
        return False, [], f"DNS_RESOLUTION_FAILED:{clean_host}:{exc}"

    if not infos:
        return False, [], f"DNS_RESOLUTION_EMPTY:{clean_host}"

    validated_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        try:
            sockaddr = info[4]
            ip_str = str(sockaddr[0])
        except (IndexError, TypeError):
            return False, [], f"DNS_RESOLUTION_INVALID_RECORD:{clean_host}"
        if "%" in ip_str:
            return False, [], f"SSRF_BLOCKED_DNS_IP:{ip_str}"
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, [], f"DNS_RESOLUTION_INVALID_IP:{ip_str}"
        if not _is_global_ip(ip):
            return False, [], f"SSRF_BLOCKED_DNS_IP:{ip.compressed}"
        normalized_ip = ip.compressed
        if normalized_ip not in seen:
            seen.add(normalized_ip)
            validated_ips.append(normalized_ip)

    if not validated_ips:
        return False, [], f"DNS_RESOLUTION_EMPTY:{clean_host}"

    return True, validated_ips, "OK"


def _read_bounded_response(resp: httpx.Response, max_bytes: int) -> bytes:
    """
    Read a streaming HTTP response with strict encoding and size enforcement:
    - Fail closed on any Content-Encoding other than absent/identity before reading body.
    - Reject invalid/conflicting/oversized Content-Length before reading body.
    - Enforce actual streamed bytes via `iter_raw()`; abort immediately > max_bytes.

    ponytail: Requests send `Accept-Encoding: identity` and reject compressed HTTP responses
    fail-closed (`UNSUPPORTED_CONTENT_ENCODING`) because JPEG/PNG/WEBP images are already
    compressed. Ceiling: hosts that ignore `Accept-Encoding: identity` and force HTTP content
    encoding will be rejected. Upgrade path: if a required image origin mandates HTTP
    compression, add bounded streaming decompression with strict wire+decoded caps or route
    through a dedicated media proxy.
    """
    encodings = [
        enc.strip().lower()
        for enc in resp.headers.get_list("content-encoding", split_commas=True)
        if enc.strip()
    ]
    unsupported_encodings = [enc for enc in encodings if enc != "identity"]
    if unsupported_encodings:
        raise _MediaFetchError(f"UNSUPPORTED_CONTENT_ENCODING:{','.join(unsupported_encodings)}")

    content_lengths = resp.headers.get_list("content-length", split_commas=True)
    if content_lengths:
        parsed_lengths: set[int] = set()
        for raw_cl in content_lengths:
            try:
                cl = int(raw_cl.strip())
            except ValueError as exc:
                raise _MediaFetchError("INVALID_CONTENT_LENGTH") from exc
            if cl < 0:
                raise _MediaFetchError("INVALID_CONTENT_LENGTH")
            parsed_lengths.add(cl)
        if len(parsed_lengths) > 1:
            raise _MediaFetchError("CONFLICTING_CONTENT_LENGTH")
        declared_len = next(iter(parsed_lengths))
        if declared_len > max_bytes:
            raise _MediaFetchError(f"IMAGE_EXCEEDS_MAX_SIZE:{declared_len}>{max_bytes}")

    buf = bytearray()
    for chunk in resp.iter_raw():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise _MediaFetchError(f"IMAGE_EXCEEDS_MAX_SIZE:{len(buf) + len(chunk)}>{max_bytes}")
        buf.extend(chunk)
    return bytes(buf)


def detect_image_mime_from_magic_bytes(data: bytes) -> str | None:
    """Inspect magic bytes so we don't trust spoofed Content-Type headers (Google Drive HTML preview pages are caught here)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class MediaCacheManager:
    """
    F6 & NFR-01 / IMP-04:
    - Converts Google Drive preview URLs to direct download URLs.
    - Enforces strict HTTPS URL parsing + DNS fail-closed global IP validation.
    - Blocks DNS rebinding by connecting directly to validated IP with original Host + TLS SNI/cert verification.
    - Disables automatic redirects (`follow_redirects=False`) and env proxies (`trust_env=False`);
      validates every redirect hop with hop cap and loop detection.
    - Rejects non-identity Content-Encoding fail-closed (`UNSUPPORTED_CONTENT_ENCODING`) and
      streams identity response bodies with bounded size (<= 10MB) and max 4 images per SKU.
    - Verifies actual image magic bytes (JPEG, PNG, WEBP) so HTML error/preview pages are rejected.
    - Caches validated image files under `data/media_cache/<sku>/`.
    """

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        max_bytes: int = MAX_IMAGE_BYTES,
        *,
        max_redirects: int = MAX_REDIRECT_HOPS,
        timeout: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
        dns_resolver: Callable[..., Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir or settings.media_cache_dir)
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.timeout = timeout
        self.dns_resolver = dns_resolver
        self.transport = transport

    def _build_http_client(self) -> httpx.Client:
        """
        Build an isolated httpx.Client with:
        - `follow_redirects=False`: every redirect hop is explicitly validated before following.
        - `trust_env=False`: ignores HTTP(S)_PROXY/ALL_PROXY/SSL_CERT_FILE env vars.
        - `verify=True`: strict TLS certificate & hostname verification against `sni_hostname`.
        - `max_keepalive_connections=0`: avoids reusing TLS connections across distinct SNI hosts sharing an IP.
        """
        return httpx.Client(
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
            verify=True,
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=4),
            transport=self.transport,
        )

    def _download_url_bytes(self, initial_url: str) -> bytes:
        ok, norm_or_reason, host_ascii = _parse_and_validate_https_url(initial_url)
        if not ok:
            raise _MediaFetchError(norm_or_reason)

        current_url = norm_or_reason
        current_host = host_ascii
        visited_urls: set[str] = {current_url.split("#", 1)[0]}

        with self._build_http_client() as client:
            for hop in range(self.max_redirects + 1):
                dns_ok, validated_ips, dns_reason = resolve_and_validate_host_ips(
                    current_host,
                    443,
                    dns_resolver=self.dns_resolver,
                )
                if not dns_ok:
                    raise _MediaFetchError(dns_reason)

                try:
                    parsed_httpx_url = httpx.URL(current_url)
                except httpx.InvalidURL as exc:
                    raise _MediaFetchError("INVALID_URL") from exc

                host_header = f"[{current_host}]" if ":" in current_host else current_host
                request_headers = {
                    "Host": host_header,
                    "Accept-Encoding": "identity",
                }
                # Native httpcore.HTTPConnection._connect uses `extensions["sni_hostname"]`
                # as `server_hostname` in `ssl_context.wrap_socket(...)`, preserving TLS SNI
                # and certificate hostname verification while connecting directly to `pinned_ip`.
                request_extensions = {"sni_hostname": current_host}

                redirect_target: str | None = None
                last_connect_exc: Exception | None = None

                for pinned_ip in validated_ips:
                    pinned_url = parsed_httpx_url.copy_with(
                        host=pinned_ip,
                        port=None,
                        fragment=None,
                    )
                    try:
                        with client.stream(
                            "GET",
                            pinned_url,
                            headers=request_headers,
                            extensions=request_extensions,
                        ) as resp:
                            if resp.status_code in REDIRECT_STATUS_CODES:
                                location = resp.headers.get("location", "").strip()
                                if not location:
                                    raise _MediaFetchError("REDIRECT_MISSING_LOCATION")
                                try:
                                    redirect_target = urljoin(current_url, location)
                                except ValueError as exc:
                                    raise _MediaFetchError("REDIRECT_BLOCKED:INVALID_URL_SYNTAX") from exc
                                break
                            if resp.status_code != 200:
                                raise _MediaFetchError(f"HTTP {resp.status_code}")
                            return _read_bounded_response(resp, self.max_bytes)
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        last_connect_exc = exc
                        continue

                if redirect_target is None:
                    raise _MediaFetchError(
                        f"CONNECT_FAILED:{last_connect_exc}"
                        if last_connect_exc is not None
                        else "CONNECT_FAILED"
                    )

                next_ok, next_norm_or_reason, next_host = _parse_and_validate_https_url(
                    redirect_target
                )
                if not next_ok:
                    raise _MediaFetchError(f"REDIRECT_BLOCKED:{next_norm_or_reason}")

                next_canon = next_norm_or_reason.split("#", 1)[0]
                if next_canon in visited_urls:
                    raise _MediaFetchError("REDIRECT_LOOP_DETECTED")

                if hop >= self.max_redirects:
                    raise _MediaFetchError(f"REDIRECT_LIMIT_EXCEEDED:{self.max_redirects}")

                visited_urls.add(next_canon)
                current_url = next_norm_or_reason
                current_host = next_host

        raise _MediaFetchError(f"REDIRECT_LIMIT_EXCEEDED:{self.max_redirects}")

    def get_sku_dir(self, sku: str) -> Path:
        safe_sku = "".join(c for c in sku if c.isalnum() or c in ("-", "_"))
        d = self.cache_dir / safe_sku
        d.mkdir(parents=True, exist_ok=True)
        return d

    def validate_and_cache_bytes(
        self,
        *,
        sku: str,
        source_url: str,
        raw_bytes: bytes,
    ) -> tuple[bool, CachedMediaFile | None, str]:
        safe, norm_or_reason = is_safe_external_https_url(source_url)
        if not safe:
            return False, None, norm_or_reason

        if len(raw_bytes) == 0:
            return False, None, "EMPTY_IMAGE_PAYLOAD"

        if len(raw_bytes) > self.max_bytes:
            return False, None, f"IMAGE_EXCEEDS_MAX_SIZE:{len(raw_bytes)}>{self.max_bytes}"

        mime = detect_image_mime_from_magic_bytes(raw_bytes)
        if mime not in ALLOWED_IMAGE_MIMES:
            return False, None, "INVALID_IMAGE_MAGIC_BYTES_OR_HTML_PREVIEW"

        ext = ALLOWED_IMAGE_MIMES[mime]
        url_hash = hashlib.sha256(norm_or_reason.encode("utf-8")).hexdigest()[:12]
        local_path = self.get_sku_dir(sku) / f"{url_hash}{ext}"
        local_path.write_bytes(raw_bytes)

        return (
            True,
            CachedMediaFile(
                sku=sku,
                source_url=source_url,
                normalized_url=norm_or_reason,
                local_path=local_path,
                mime_type=mime,
                size_bytes=len(raw_bytes),
            ),
            "OK",
        )

    def fetch_and_cache_sku_images(
        self,
        sku: str,
        image_urls: list[str],
        fetcher: Callable[[str], bytes] | None = None,
    ) -> tuple[list[CachedMediaFile], list[str]]:
        """
        Download and cache up to 4 images for a SKU.
        `fetcher` is an optional callable `(normalized_url) -> bytes` for offline testing.
        """
        cached: list[CachedMediaFile] = []
        errors: list[str] = []

        for raw_url in image_urls[:4]:
            safe, norm_or_reason = is_safe_external_https_url(raw_url)
            if not safe:
                errors.append(f"{raw_url}: {norm_or_reason}")
                continue

            try:
                if fetcher is not None:
                    content = fetcher(norm_or_reason)
                else:
                    content = self._download_url_bytes(norm_or_reason)
            except _MediaFetchError as exc:
                errors.append(f"{norm_or_reason}: {exc.reason}")
                continue
            except Exception as exc:
                errors.append(f"{norm_or_reason}: {exc}")
                continue

            ok, media_file, reason = self.validate_and_cache_bytes(
                sku=sku,
                source_url=raw_url,
                raw_bytes=content,
            )
            if ok and media_file:
                cached.append(media_file)
            else:
                errors.append(f"{raw_url}: {reason}")

        return cached, errors
