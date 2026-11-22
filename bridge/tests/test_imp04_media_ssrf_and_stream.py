"""
IMP-04 Offline Regression Tests for MediaCacheManager SSRF, DNS Rebinding Pinning,
Redirect Validation, Proxy Isolation (`trust_env=False`), and Bounded Streaming.

Strictly offline: all DNS and HTTP/socket interactions are mocked.
"""
from __future__ import annotations

import gzip
import socket
import ssl
import zlib
from collections.abc import Iterator
from typing import Any

import httpcore
import httpx
import pytest

from app.catalog.media import (
    MediaCacheManager,
    is_safe_external_https_url,
    resolve_and_validate_host_ips,
)

VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
VALID_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
VALID_WEBP = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00"


def _dns_record(ip: str, port: int = 443) -> tuple[Any, ...]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, 6, "", sockaddr)


class _CountingByteStream(httpx.SyncByteStream):
    """Streaming body helper to verify bounded reads abort immediately without draining."""

    def __init__(self, chunk: bytes, total_chunks: int) -> None:
        self._chunk = chunk
        self._total_chunks = total_chunks
        self.chunks_yielded = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for _ in range(self._total_chunks):
            self.chunks_yielded += 1
            yield self._chunk

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "not-a-url",
        "http://images.citilap.vn/a.jpg",
        "ftp://images.citilap.vn/a.jpg",
        "javascript:alert(1)",
        "https://images.citilap.vn/a.jpg\r\nX-Test: 1",
        "https://user@images.citilap.vn/a.jpg",
        "https://user:pass@images.citilap.vn/a.jpg",
        "https://images.citilap.vn:80/a.jpg",
        "https://images.citilap.vn:8443/a.jpg",
        "https://images.citilap.vn:/a.jpg",
        "https://images.citilap.vn:abc/a.jpg",
        "https://127.0.0.1\\@images.citilap.vn/a.jpg",
        "https://localhost/a.jpg",
        "https://localhost./a.jpg",
        "https://sub.localhost/a.jpg",
        "https://printer.local/a.jpg",
        "https://host.docker.internal/a.jpg",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://127.0.0.1/a.jpg",
        "https://127.0.0.2/a.jpg",
        "https://10.0.0.1/a.jpg",
        "https://172.16.0.1/a.jpg",
        "https://192.168.1.50/a.jpg",
        "https://169.254.169.254/latest/meta-data/",
        "https://100.64.0.1/a.jpg",
        "https://0.0.0.0/a.jpg",
        "https://224.0.0.1/a.jpg",
        "https://240.0.0.1/a.jpg",
        "https://192.0.2.1/a.jpg",
        "https://127.1/a.jpg",
        "https://2130706433/a.jpg",
        "https://0177.0.0.1/a.jpg",
        "https://0x7f000001/a.jpg",
        "https://[::1]/a.jpg",
        "https://[::]/a.jpg",
        "https://[fc00::1]/a.jpg",
        "https://[fd12:3456::1]/a.jpg",
        "https://[fe80::1]/a.jpg",
        "https://[fe80::1%25eth0]/a.jpg",
        "https://[ff02::1]/a.jpg",
        "https://[2001:db8::1]/a.jpg",
        "https://[::ffff:127.0.0.1]/a.jpg",
        "https://[::ffff:10.0.0.1]/a.jpg",
        "https://[::ffff:169.254.169.254]/a.jpg",
        "https://[::ffff:93.184.216.34]/a.jpg",
        "https://[2002:7f00:1::1]/a.jpg",
        "https://[64:ff9b::127.0.0.1]/a.jpg",
        "https://[93.184.216.34]/a.jpg",
        "https://[broken/a.jpg",
        "https://bad]host/a.jpg",
    ],
)
def test_imp04_strict_https_url_blocks_ssrf_userinfo_ports_and_non_global_ips(bad_url: str):
    ok, _reason = is_safe_external_https_url(bad_url)
    assert ok is False, f"Expected URL to be blocked: {bad_url}"


def test_imp04_strict_https_url_allows_valid_domains_port_443_global_ips_and_gdrive():
    ok_domain, norm_domain = is_safe_external_https_url("https://images.citilap.vn/a.jpg")
    assert ok_domain is True and norm_domain == "https://images.citilap.vn/a.jpg"

    ok_443, _ = is_safe_external_https_url("https://images.citilap.vn:443/a.jpg")
    assert ok_443 is True

    ok_v4, _ = is_safe_external_https_url("https://93.184.216.34/a.jpg")
    assert ok_v4 is True

    ok_v6, _ = is_safe_external_https_url("https://[2606:2800:220:1:248:1893:25c8:1946]/a.jpg")
    assert ok_v6 is True

    ok_gd, norm_gd = is_safe_external_https_url(
        "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view?usp=sharing"
    )
    assert ok_gd is True
    assert norm_gd == "https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMnOpQrStUvWxYz"


def test_imp04_dns_fail_closed_private_empty_error_and_mixed_dns(tmp_path):
    requests_made: list[httpx.Request] = []

    def _never_called(request: httpx.Request) -> httpx.Response:
        requests_made.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(VALID_JPEG))

    transport = httpx.MockTransport(_never_called)

    # 1. DNS error -> fail closed
    def _dns_error(host: str, port: int, *args: Any) -> list[Any]:
        raise socket.gaierror("NXDOMAIN")

    ok_err, ips_err, reason_err = resolve_and_validate_host_ips("bad.example", dns_resolver=_dns_error)
    assert ok_err is False and ips_err == [] and "DNS_RESOLUTION_FAILED" in reason_err

    # 2. Empty DNS -> fail closed
    ok_empty, ips_empty, reason_empty = resolve_and_validate_host_ips(
        "empty.example", dns_resolver=lambda *a: []
    )
    assert ok_empty is False and ips_empty == [] and "DNS_RESOLUTION_EMPTY" in reason_empty

    # 3. Private IPv4, private IPv6, IPv4-mapped IPv6, and mixed global+private DNS -> all fail closed
    bad_dns_sets = [
        [_dns_record("127.0.0.1")],
        [_dns_record("10.0.0.8")],
        [_dns_record("169.254.169.254")],
        [_dns_record("::1")],
        [_dns_record("fc00::1")],
        [_dns_record("fe80::1")],
        [_dns_record("::ffff:127.0.0.1")],
        [_dns_record("93.184.216.34"), _dns_record("127.0.0.1")],
        [_dns_record("2606:2800:220:1:248:1893:25c8:1946"), _dns_record("10.0.0.5")],
    ]
    for records in bad_dns_sets:
        mgr = MediaCacheManager(
            cache_dir=tmp_path / "cache",
            dns_resolver=lambda *a, recs=records: recs,
            transport=transport,
        )
        cached, errors = mgr.fetch_and_cache_sku_images("SKU-DNS", ["https://cdn.citilap.vn/a.jpg"])
        assert cached == []
        assert len(errors) == 1
        assert "SSRF_BLOCKED_DNS_IP" in errors[0]

    assert requests_made == [], "No HTTP request may be sent when DNS validation fails"


def test_imp04_dns_rebinding_pinning_ipv4_ipv6_and_httpcore_sni_tls_verification(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    # 1. DNS rebinding simulation: call #1 returns global IPv4, call #2 would return 127.0.0.1
    dns_calls = 0

    def _rebinding_dns(host: str, port: int, *args: Any) -> list[Any]:
        nonlocal dns_calls
        dns_calls += 1
        if dns_calls == 1:
            return [_dns_record("93.184.216.34")]
        return [_dns_record("127.0.0.1")]

    seen_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(VALID_JPEG))

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding_dns)
    mgr_v4 = MediaCacheManager(
        cache_dir=tmp_path / "cache_v4",
        transport=httpx.MockTransport(_handler),
    )
    cached_v4, errs_v4 = mgr_v4.fetch_and_cache_sku_images(
        "SKU-V4", ["https://rebind.citilap.vn/photo.jpg?v=1"]
    )
    assert errs_v4 == []
    assert len(cached_v4) == 1
    assert dns_calls == 1, "DNS must be resolved once per hop; no second resolution for connect"
    assert len(seen_requests) == 1
    assert seen_requests[0].url.host == "93.184.216.34"
    assert seen_requests[0].headers["host"] == "rebind.citilap.vn"
    assert seen_requests[0].extensions["sni_hostname"] == "rebind.citilap.vn"

    # 2. Global IPv6 pinning preserves original Host and SNI
    seen_v6: list[httpx.Request] = []

    def _v6_handler(request: httpx.Request) -> httpx.Response:
        seen_v6.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(VALID_PNG))

    mgr_v6 = MediaCacheManager(
        cache_dir=tmp_path / "cache_v6",
        dns_resolver=lambda *a: [_dns_record("2606:2800:220:1:248:1893:25c8:1946")],
        transport=httpx.MockTransport(_v6_handler),
    )
    cached_v6, errs_v6 = mgr_v6.fetch_and_cache_sku_images(
        "SKU-V6", ["https://ipv6.citilap.vn/img.png"]
    )
    assert errs_v6 == []
    assert len(cached_v6) == 1 and cached_v6[0].mime_type == "image/png"
    assert seen_v6[0].url.host == "2606:2800:220:1:248:1893:25c8:1946"
    assert seen_v6[0].headers["host"] == "ipv6.citilap.vn"
    assert seen_v6[0].extensions["sni_hostname"] == "ipv6.citilap.vn"

    # 3. Verify native httpcore.HTTPConnection connects TCP to pinned IP and passes SNI + strict SSLContext
    tcp_targets: list[tuple[str, int]] = []
    tls_calls: list[tuple[str | None, ssl.VerifyMode, bool]] = []
    written_wire = bytearray()

    class _SpyStream(httpcore.NetworkStream):
        def __init__(self) -> None:
            self._response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Length: " + str(len(VALID_WEBP)).encode("ascii") + b"\r\n"
                b"Connection: close\r\n\r\n" + VALID_WEBP
            )
            self._offset = 0

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            chunk = self._response[self._offset : self._offset + max_bytes]
            self._offset += len(chunk)
            return chunk

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            written_wire.extend(buffer)

        def close(self) -> None:
            pass

        def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.NetworkStream:
            tls_calls.append((server_hostname, ssl_context.verify_mode, ssl_context.check_hostname))
            return self

    class _SpyBackend(httpcore.NetworkBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.NetworkStream:
            tcp_targets.append((host, port))
            return _SpyStream()

    ssl_ctx = httpx.create_ssl_context(verify=True, trust_env=False)
    conn = httpcore.HTTPConnection(
        origin=httpcore.Origin(b"https", b"93.184.216.34", 443),
        ssl_context=ssl_ctx,
        network_backend=_SpyBackend(),
    )
    hc_req = httpcore.Request(
        method=b"GET",
        url=httpcore.URL(scheme=b"https", host=b"93.184.216.34", port=None, target=b"/img.webp"),
        headers=[(b"Host", b"images.citilap.vn"), (b"Accept-Encoding", b"identity")],
        extensions={"sni_hostname": "images.citilap.vn"},
    )
    with conn:
        hc_resp = conn.handle_request(hc_req)
        assert hc_resp.status == 200
        assert hc_resp.read() == VALID_WEBP

    assert tcp_targets == [("93.184.216.34", 443)]
    assert tls_calls == [("images.citilap.vn", ssl.CERT_REQUIRED, True)]
    assert b"host: images.citilap.vn\r\n" in bytes(written_wire).lower()


def test_imp04_trust_env_false_ignores_env_proxies_and_disables_auto_redirects(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9999")

    mgr = MediaCacheManager(cache_dir=tmp_path / "cache")
    with mgr._build_http_client() as client:
        assert client.trust_env is False
        assert client.follow_redirects is False
        assert client._mounts == {}


def test_imp04_redirects_validate_every_hop_block_http_private_loops_and_hop_limit(tmp_path):
    dns_map = {
        "drive.google.com": [_dns_record("142.250.190.46")],
        "drive.usercontent.google.com": [_dns_record("142.250.190.78")],
        "start.citilap.vn": [_dns_record("93.184.216.34")],
        "hop1.citilap.vn": [_dns_record("93.184.216.35")],
        "hop2.citilap.vn": [_dns_record("93.184.216.36")],
        "hop3.citilap.vn": [_dns_record("93.184.216.37")],
        "internal.citilap.vn": [_dns_record("10.0.0.42")],
    }

    def _dns(host: str, port: int, *args: Any) -> list[Any]:
        return dns_map[host]

    # 1. Valid HTTPS redirect (Google Drive preview -> uc?export=download -> usercontent -> 200 PNG)
    gdrive_hosts: list[tuple[str, str, str]] = []

    def _gdrive_handler(request: httpx.Request) -> httpx.Response:
        gdrive_hosts.append(
            (request.url.host, request.headers["host"], str(request.extensions.get("sni_hostname")))
        )
        if request.headers["host"] == "drive.google.com":
            return httpx.Response(
                302,
                headers={"Location": "https://drive.usercontent.google.com/download?id=123"},
            )
        return httpx.Response(200, stream=httpx.ByteStream(VALID_PNG))

    mgr_ok = MediaCacheManager(
        cache_dir=tmp_path / "cache_gd",
        dns_resolver=_dns,
        transport=httpx.MockTransport(_gdrive_handler),
    )
    cached_gd, errs_gd = mgr_ok.fetch_and_cache_sku_images(
        "SKU-GD", ["https://drive.google.com/file/d/1AbCdEfGhIjKl/view?usp=sharing"]
    )
    assert errs_gd == []
    assert len(cached_gd) == 1 and cached_gd[0].mime_type == "image/png"
    assert gdrive_hosts == [
        ("142.250.190.46", "drive.google.com", "drive.google.com"),
        ("142.250.190.78", "drive.usercontent.google.com", "drive.usercontent.google.com"),
    ]

    # 2. Redirect to HTTP -> blocked, second hop never requested
    http_calls = 0

    def _to_http(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(302, headers={"Location": "http://start.citilap.vn/downgraded.jpg"})

    mgr_http = MediaCacheManager(
        cache_dir=tmp_path / "cache_http",
        dns_resolver=_dns,
        transport=httpx.MockTransport(_to_http),
    )
    cached, errs = mgr_http.fetch_and_cache_sku_images("SKU-R1", ["https://start.citilap.vn/a.jpg"])
    assert cached == [] and len(errs) == 1 and "SCHEME_NOT_HTTPS" in errs[0]
    assert http_calls == 1

    # 3. Redirect to private IP literal / blocked host and private-DNS host -> blocked before connecting
    for target_loc, expected_err in [
        ("https://127.0.0.1/secret.jpg", "REDIRECT_BLOCKED:SSRF_BLOCKED_HOST"),
        ("https://[::1]/secret.jpg", "REDIRECT_BLOCKED:SSRF_BLOCKED_IP"),
        ("https://169.254.169.254/latest", "REDIRECT_BLOCKED:SSRF_BLOCKED_HOST"),
        ("https://10.0.0.1/secret.jpg", "REDIRECT_BLOCKED:SSRF_BLOCKED_IP"),
        ("https://internal.citilap.vn/secret.jpg", "SSRF_BLOCKED_DNS_IP"),
    ]:
        calls = 0

        def _to_priv(request: httpx.Request, loc: str = target_loc) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(302, headers={"Location": loc})

        mgr_priv = MediaCacheManager(
            cache_dir=tmp_path / "cache_priv",
            dns_resolver=_dns,
            transport=httpx.MockTransport(_to_priv),
        )
        cached, errs = mgr_priv.fetch_and_cache_sku_images(
            "SKU-R2", ["https://start.citilap.vn/a.jpg"]
        )
        assert cached == [] and len(errs) == 1 and expected_err in errs[0]
        assert calls == 1

    # 4. Redirect loop (start -> hop1 -> start) -> blocked with REDIRECT_LOOP_DETECTED
    def _loop(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "start.citilap.vn":
            return httpx.Response(302, headers={"Location": "https://hop1.citilap.vn/b.jpg"})
        return httpx.Response(302, headers={"Location": "https://start.citilap.vn/a.jpg"})

    mgr_loop = MediaCacheManager(
        cache_dir=tmp_path / "cache_loop",
        dns_resolver=_dns,
        transport=httpx.MockTransport(_loop),
    )
    cached, errs = mgr_loop.fetch_and_cache_sku_images("SKU-LOOP", ["https://start.citilap.vn/a.jpg"])
    assert cached == [] and len(errs) == 1 and "REDIRECT_LOOP_DETECTED" in errs[0]

    # 5. Redirect hop limit exceeded (max_redirects=2; start -> hop1 -> hop2 -> hop3)
    def _chain(request: httpx.Request) -> httpx.Response:
        nxt = {
            "start.citilap.vn": "https://hop1.citilap.vn/1.jpg",
            "hop1.citilap.vn": "https://hop2.citilap.vn/2.jpg",
            "hop2.citilap.vn": "https://hop3.citilap.vn/3.jpg",
        }[request.headers["host"]]
        return httpx.Response(302, headers={"Location": nxt})

    mgr_cap = MediaCacheManager(
        cache_dir=tmp_path / "cache_cap",
        max_redirects=2,
        dns_resolver=_dns,
        transport=httpx.MockTransport(_chain),
    )
    cached, errs = mgr_cap.fetch_and_cache_sku_images("SKU-CAP", ["https://start.citilap.vn/a.jpg"])
    assert cached == [] and len(errs) == 1 and "REDIRECT_LIMIT_EXCEEDED" in errs[0]


def test_imp04_bounded_stream_content_length_chunked_lying_length_and_decompression_bomb(tmp_path):
    def _dns_ok(*_args: Any) -> list[Any]:
        return [_dns_record("93.184.216.34")]

    limit = 4096

    # 1. Oversized Content-Length rejected BEFORE reading any body chunk
    stream_cl = _CountingByteStream(b"A" * 1024, 10)
    mgr_cl = MediaCacheManager(
        cache_dir=tmp_path / "cache_cl",
        max_bytes=limit,
        dns_resolver=_dns_ok,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"Content-Length": str(limit + 1)},
                stream=stream_cl,
            )
        ),
    )
    cached, errs = mgr_cl.fetch_and_cache_sku_images("SKU-CL", ["https://cdn.citilap.vn/big.jpg"])
    assert cached == [] and len(errs) == 1 and "IMAGE_EXCEEDS_MAX_SIZE" in errs[0]
    assert stream_cl.chunks_yielded == 0
    assert stream_cl.closed is True

    # 2. Chunked stream (no Content-Length) aborts immediately upon crossing max_bytes
    stream_chunked = _CountingByteStream(b"B" * 1024, 50)
    mgr_chunked = MediaCacheManager(
        cache_dir=tmp_path / "cache_chunked",
        max_bytes=limit,
        dns_resolver=_dns_ok,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, stream=stream_chunked)
        ),
    )
    cached, errs = mgr_chunked.fetch_and_cache_sku_images(
        "SKU-CHUNKED", ["https://cdn.citilap.vn/chunked.jpg"]
    )
    assert cached == [] and len(errs) == 1 and "IMAGE_EXCEEDS_MAX_SIZE" in errs[0]
    assert stream_chunked.chunks_yielded == 5  # 4 * 1024 == limit, aborted on 5th chunk (not 50)
    assert stream_chunked.closed is True

    # 3. Lying small Content-Length still enforces actual streamed bytes
    stream_lie = _CountingByteStream(b"C" * 1024, 20)
    mgr_lie = MediaCacheManager(
        cache_dir=tmp_path / "cache_lie",
        max_bytes=limit,
        dns_resolver=_dns_ok,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"Content-Length": "100"},
                stream=stream_lie,
            )
        ),
    )
    cached, errs = mgr_lie.fetch_and_cache_sku_images("SKU-LIE", ["https://cdn.citilap.vn/lie.jpg"])
    assert cached == [] and len(errs) == 1 and "IMAGE_EXCEEDS_MAX_SIZE" in errs[0]
    assert stream_lie.chunks_yielded == 5
    assert stream_lie.closed is True

    # 4. Compressed HTTP responses (gzip/deflate/br, including gzip bomb) fail closed BEFORE reading body
    bomb_gzip = gzip.compress(b"\x00" * (256 * 1024))
    assert len(bomb_gzip) < limit
    for enc, payload in [
        ("gzip", bomb_gzip),
        ("gzip", gzip.compress(VALID_JPEG)),
        ("deflate", zlib.compress(VALID_JPEG)),
        ("br", b"compressed-br-payload"),
    ]:
        enc_stream = _CountingByteStream(payload, 1)

        def _enc_handler(
            _req: httpx.Request,
            e: str = enc,
            p: bytes = payload,
            s: _CountingByteStream = enc_stream,
        ) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Encoding": e, "Content-Length": str(len(p))},
                stream=s,
            )

        mgr_comp = MediaCacheManager(
            cache_dir=tmp_path / f"cache_{enc}_{len(payload)}",
            max_bytes=limit,
            dns_resolver=_dns_ok,
            transport=httpx.MockTransport(_enc_handler),
        )
        cached_rej, errs_rej = mgr_comp.fetch_and_cache_sku_images(
            "SKU-COMP", [f"https://cdn.citilap.vn/{enc}.jpg"]
        )
        assert cached_rej == []
        assert len(errs_rej) == 1 and f"UNSUPPORTED_CONTENT_ENCODING:{enc}" in errs_rej[0]
        assert enc_stream.chunks_yielded == 0
        assert enc_stream.closed is True

    # 5. Explicit `Content-Encoding: identity` streams normally through `iter_raw()`
    mgr_ident = MediaCacheManager(
        cache_dir=tmp_path / "cache_identity",
        max_bytes=limit,
        dns_resolver=_dns_ok,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"Content-Encoding": "identity", "Content-Length": str(len(VALID_JPEG))},
                stream=httpx.ByteStream(VALID_JPEG),
            )
        ),
    )
    cached_id, errs_id = mgr_ident.fetch_and_cache_sku_images(
        "SKU-IDENT", ["https://cdn.citilap.vn/ident.jpg"]
    )
    assert errs_id == []
    assert len(cached_id) == 1 and cached_id[0].mime_type == "image/jpeg"


def test_imp04_valid_images_magic_check_max_4_per_sku_and_legacy_fetcher_compat(tmp_path):
    def _dns_ok(*_args: Any) -> list[Any]:
        return [_dns_record("93.184.216.34")]

    payloads = {
        "/1.jpg": VALID_JPEG,
        "/2.png": VALID_PNG,
        "/3.webp": VALID_WEBP,
        "/4.jpg": VALID_JPEG,
        "/5.jpg": VALID_JPEG,
        "/html.jpg": b"<!DOCTYPE html><html>not an image</html>",
    }
    requested_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return httpx.Response(
            200,
            headers={"Content-Type": "image/jpeg"},
            stream=httpx.ByteStream(payloads[request.url.path]),
        )

    mgr = MediaCacheManager(
        cache_dir=tmp_path / "cache_valid",
        dns_resolver=_dns_ok,
        transport=httpx.MockTransport(_handler),
    )

    # Max 4 images per SKU (5th URL ignored)
    cached, errs = mgr.fetch_and_cache_sku_images(
        "SKU-MAX4",
        [
            "https://images.citilap.vn/1.jpg",
            "https://images.citilap.vn/2.png",
            "https://images.citilap.vn/3.webp",
            "https://images.citilap.vn/4.jpg",
            "https://images.citilap.vn/5.jpg",
        ],
    )
    assert errs == []
    assert len(cached) == 4
    assert [c.mime_type for c in cached] == ["image/jpeg", "image/png", "image/webp", "image/jpeg"]
    assert "/5.jpg" not in requested_paths

    # Spoofed Content-Type with HTML body rejected by magic-byte check
    cached_html, errs_html = mgr.fetch_and_cache_sku_images(
        "SKU-HTML", ["https://images.citilap.vn/html.jpg"]
    )
    assert cached_html == []
    assert len(errs_html) == 1 and "INVALID_IMAGE_MAGIC_BYTES_OR_HTML_PREVIEW" in errs_html[0]

    # Malformed bracket URLs return false reason in batch download without raising ValueError
    cached_bad, errs_bad = mgr.fetch_and_cache_sku_images(
        "SKU-BAD-BRACKET",
        [
            "https://[93.184.216.34]/a.jpg",
            "https://[broken/a.jpg",
            "https://images.citilap.vn/1.jpg",
        ],
    )
    assert len(cached_bad) == 1 and cached_bad[0].mime_type == "image/jpeg"
    assert len(errs_bad) == 2
    assert "INVALID_URL_SYNTAX" in errs_bad[0]
    assert "INVALID_URL_SYNTAX" in errs_bad[1]

    # Legacy fetcher callback continues to work offline without DNS resolution
    mgr_legacy = MediaCacheManager(cache_dir=tmp_path / "cache_legacy")
    cached_leg, errs_leg = mgr_legacy.fetch_and_cache_sku_images(
        "SKU-LEGACY",
        ["https://drive.google.com/file/d/1LegacyId123/view?usp=sharing"],
        fetcher=lambda norm_url: VALID_JPEG,
    )
    assert errs_leg == []
    assert len(cached_leg) == 1
    assert cached_leg[0].normalized_url == "https://drive.google.com/uc?export=download&id=1LegacyId123"
    assert cached_leg[0].local_path.exists()
