"""CI-only smoke of the actual pinned native executable with *empty* synthetic profile.

No login, send, real session files or real provider data. Local status and
profile-lock checks only, on an ephemeral Windows runner.
"""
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


def choose_ports():
    listeners = []
    ports = []
    try:
        for port in range(17890, 17910):
            listener = socket.socket()
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                listener.close()
                continue
            listeners.append(listener)
            ports.append(port)
            if len(ports) == 2:
                return ports
        raise RuntimeError("CI has fewer than two unused managed ports")
    finally:
        for listener in listeners:
            listener.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("This smoke is restricted to disposable Windows CI")
    exe = args.exe.resolve(strict=True)
    evidence = args.evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    token = "p02-ci-fixture-only"
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
    env.update({
        "CTDOZLITE_MANAGED_UIN": "990000001",
        "CTDOZLITE_API_TOKEN": token,
        # No provider network is expected from this logged-out native smoke.
        "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
        "ALL_PROXY": "http://127.0.0.1:1", "NO_PROXY": "127.0.0.1,localhost",
    })
    report = {"checks": [], "profile": "empty disposable runner directory",
              "listener_active": False, "live_zalo": False}
    processes = []
    opener = build_opener(ProxyHandler({}))
    port, collision_port = choose_ports()

    def request(target_port, path, bearer=None):
        headers = {} if bearer is None else {"Authorization": f"Bearer {bearer}"}
        try:
            with opener.open(Request(f"http://127.0.0.1:{target_port}{path}", headers=headers), timeout=2) as r:
                return r.status, json.loads(r.read())
        except HTTPError as e:
            return e.code, json.loads(e.read())

    def wait_ready(proc, target_port):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Native managed process exited early: {proc.returncode}")
            try:
                code, data = request(target_port, "/api/v1/status", token)
                assert code == 200, code
                assert data["managed_mode"] is True and data["managed_state"] == "NEEDS_QR", data
                assert data["logged_in"] is False and data["listener_active"] is False
                assert data["threads_in_db"] == 0
                return data
            except (ConnectionError, URLError, TimeoutError):
                time.sleep(0.2)
        raise RuntimeError("Native managed API did not become ready")

    def stop_exact(proc):
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)

    with tempfile.TemporaryDirectory(prefix="citilap-p02-native-") as temp:
        root = Path(temp).resolve()
        profile = root / "profile"
        profile.mkdir()
        env["APPDATA"] = str(root / "appdata")
        env["LOCALAPPDATA"] = str(root / "localappdata")
        env["USERPROFILE"] = str(root)
        for name in ("APPDATA", "LOCALAPPDATA"):
            Path(env[name]).mkdir()

        def launch(target_port, name):
            # Same isolated data dir; distinct port for collision check so
            # rejection proves profile ownership, not an occupied port.
            with (evidence / f"{name}.log").open("wb") as log:
                proc = subprocess.Popen(
                    [str(exe), "--mode", "host", "--api-only", "--api-port", str(target_port),
                     "--data-dir", str(profile)],
                    cwd=profile, env=env, stdout=log, stderr=subprocess.STDOUT,
                )
            processes.append(proc)
            return proc

        try:
            first = launch(port, "first")
            status = wait_ready(first, port)
            report["initial_status"] = {k: status[k] for k in (
                "app", "version", "managed_mode", "managed_state", "listener_active", "logged_in", "threads_in_db"
            )}
            report["checks"].append("Actual native --api-only process starts independently on empty isolated profile")
            assert request(port, "/api/v1/status")[0] == 401
            assert request(port, "/api/v1/status", "incorrect-fixture-token")[0] == 401
            assert request(port, "/api/v1/threads", token)[0] == 403
            report["checks"].append("Missing/wrong API token denied; logged-out data access blocked")
            other = launch(collision_port, "duplicate")
            other_rc = other.wait(timeout=15)
            assert other_rc != 0, "Second managed process unexpectedly succeeded"
            assert first.poll() is None
            assert request(port, "/api/v1/status", token)[1]["managed_state"] == "NEEDS_QR"
            report["checks"].append("Same profile duplicate rejected even on another port")
            report["duplicate_exit_code"] = other_rc
            stop_exact(first)
            restarted = launch(port, "restart")
            status = wait_ready(restarted, port)
            assert status["threads_in_db"] == 0
            report["checks"].append("Exact native process stop and restart releases profile ownership safely")
        finally:
            for p in reversed(processes):
                stop_exact(p)
            (evidence / "managed-report.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8"
            )
            print(json.dumps(report, indent=2, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
