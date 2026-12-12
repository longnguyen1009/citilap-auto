"""A configured runtime DB must remain untouched by pytest's default app lifespan."""
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys


def test_conftest_protects_configured_database_before_app_import(tmp_path):
    sentinel = tmp_path / "configured-runtime.sqlite"
    with sqlite3.connect(sentinel) as connection:
        connection.execute("CREATE TABLE sentinel (value TEXT)")
        connection.execute("INSERT INTO sentinel VALUES ('must remain unchanged')")
    original_hash = hashlib.sha256(sentinel.read_bytes()).hexdigest()
    configured_dirs = {}
    for variable in ("PROFILES_BASE_DIR", "MEDIA_CACHE_DIR", "SPEC_CARDS_DIR", "BRAINS_DIR", "CONNECTORS_STATE_DIR"):
        directory = tmp_path / variable.lower()
        directory.mkdir()
        (directory / "sentinel.txt").write_text("must remain unchanged", encoding="utf-8")
        configured_dirs[variable] = str(directory)
    root = Path(__file__).resolve().parents[1]
    child_env = os.environ.copy()
    child_env.update({
        "DATABASE_URL": f"sqlite:///{sentinel.as_posix()}",
        "AI_PROVIDER_MODE": "heuristic_fallback",
        **configured_dirs,
    })
    code = """
import runpy
runpy.run_path('tests/conftest.py')
from fastapi.testclient import TestClient
from app.api import app
with TestClient(app):
    pass
"""
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=root, env=child_env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert hashlib.sha256(sentinel.read_bytes()).hexdigest() == original_hash, (
        "Default API lifespan modified configured runtime DB despite loading test conftest"
    )
    for directory in configured_dirs.values():
        assert sorted(path.name for path in Path(directory).iterdir()) == ["sentinel.txt"], (
            f"Default API lifespan wrote into configured runtime directory: {Path(directory).name}"
        )
        assert (Path(directory) / "sentinel.txt").read_text(encoding="utf-8") == "must remain unchanged"
