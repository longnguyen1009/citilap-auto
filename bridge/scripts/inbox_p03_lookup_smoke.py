"""CI-only native lookup boundary probe on a disposable logged-out profile."""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from inbox_p02_managed_smoke import choose_ports


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--local-empty-profile", action="store_true",
                        help="Run on Windows with an isolated empty profile and the Bridge adapter")
    args = parser.parse_args()
    if sys.platform != "win32" or (not args.local_empty_profile and os.environ.get("GITHUB_ACTIONS") != "true"):
        raise RuntimeError("Use Windows CI or explicitly select --local-empty-profile")
    exe = args.exe.resolve(strict=True)
    output = args.evidence.resolve()
    output.mkdir(parents=True, exist_ok=True)
    import secrets
    general = secrets.token_urlsafe(32)
    lookup = secrets.token_urlsafe(32)
    uin = "990000001"
    phone = "0912345678"  # Synthetic input; logged-out, never goes to a provider.
    path = "/api/v1/lookup/phone"
    port, _ = choose_ports()
    opener = build_opener(ProxyHandler({}))
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
    env.update({"CTDOZLITE_API_TOKEN": general, "CTDOZLITE_MANAGED_UIN": uin,
                "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
                "ALL_PROXY": "http://127.0.0.1:1", "NO_PROXY": "127.0.0.1,localhost"})
    report = {"checks": [], "live_zalo": False, "logged_in": False, "profile": "empty disposable CI"}

    def call(route, token=None, body=None):
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        raw = None if body is None else json.dumps(body).encode()
        if raw is not None:
            headers["Content-Type"] = "application/json"
        req = Request(f"http://127.0.0.1:{port}{route}", headers=headers, data=raw)
        try:
            with opener.open(req, timeout=3) as response:
                status, data = response.status, response.read()
        except HTTPError as error:
            status, data = error.code, error.read()
        assert phone.encode() not in data and lookup.encode() not in data and general.encode() not in data
        return status, json.loads(data)

    def wait(proc):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("Native fixture exited before ready")
            try:
                code, data = call("/api/v1/status", general)
                assert code == 200 and data["managed_state"] == "NEEDS_QR"
                assert data["logged_in"] is False and data["listener_active"] is False
                return
            except (ConnectionError, URLError, TimeoutError):
                time.sleep(.2)
        raise RuntimeError("Native fixture did not become ready")

    valid = {"uin": uin, "phone": phone}
    with tempfile.TemporaryDirectory(prefix="citilap-p03-native-") as temp:
        root = Path(temp).resolve()
        profile = root / "profile"
        profile.mkdir()
        for var, folder in (("APPDATA", "appdata"), ("LOCALAPPDATA", "localappdata"), ("USERPROFILE", "user")):
            dest = root / folder
            dest.mkdir()
            env[var] = str(dest)

        def run(name, lookup_value):
            child_env = dict(env)
            if lookup_value is not None:
                child_env["CTDOZLITE_LOOKUP_TOKEN"] = lookup_value
            with (output / f"{name}.log").open("wb") as log:
                return subprocess.Popen([str(exe), "--mode", "host", "--api-only", "--api-port", str(port),
                                         "--data-dir", str(profile)], cwd=profile, env=child_env,
                                        stdout=log, stderr=subprocess.STDOUT)

        def stop(proc):
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)

        first = run("scoped", lookup)
        try:
            wait(first)
            assert call('/api/v1/status', general)[1]['phone_lookup_v1'] is True
            if args.local_empty_profile:
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                from app.connectors import ctdozlite
                from app.connectors.managed_phone_lookup import ManagedLookupBinding, ManagedPhoneLookupAdapter
                assert ctdozlite._find_loopback_listener_pid(port) == first.pid
                binding = ManagedLookupBinding("acc_zalo_" + uin, "fixture", uin, port, lookup)
                adapter = ManagedPhoneLookupAdapter(lambda *_: binding)
                assert adapter.lookup(binding.account_id, "fixture", uin, phone).status == "OFFLINE"
                report["checks"].append("Bridge verified real listener PID and handled logged-out Rust response")
            assert call(path, None, valid)[0] == 401
            assert call(path, general, valid)[0] == 401
            assert call(path, "incorrect", valid)[0] == 401
            assert call("/api/v1/status", lookup)[0] == 401
            assert call("/api/v1/threads", lookup)[0] == 401
            report["checks"].append("Dedicated lookup token cannot authorize general API; general or missing token cannot authorize lookup")
            assert call(path, lookup, valid) == (403, {"status": "OFFLINE"})
            assert call(path, lookup, {"uin": "990000002", "phone": phone})[0] == 400
            assert call(path, lookup, {**valid, "extra": True})[0] == 400
            assert call(path + "?x=1", lookup, valid)[0] == 400
            report["checks"].append("Logged-out profile blocked; wrong nick, extra fields, and URL queries rejected")
            raw = json.dumps(valid).encode()
            with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
                sock.sendall((f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {lookup}\r\n"
                              f"Authorization: Bearer {general}\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n").encode() + raw)
                response = sock.recv(4096)
                assert response.startswith(b"HTTP/1.1 401 ")
            report["checks"].append("Duplicate Authorization headers rejected")
        finally:
            stop(first)
        for name, value in (("unset", None), ("too-short", "short"), ("same-as-general", general)):
            proc = run(name, value)
            try:
                wait(proc)
                assert call('/api/v1/status', general)[1]['phone_lookup_v1'] is False
                assert call(path, general, valid)[0] == 401
                assert call(path, lookup, valid)[0] == 401
            finally:
                stop(proc)
        report["checks"].append("Unset/short/shared lookup credential stays disabled across restart")

    for f in output.glob("*.log"):
        raw = f.read_bytes()
        assert all(marker.encode() not in raw for marker in (phone, general, lookup))
    (output / "lookup-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
