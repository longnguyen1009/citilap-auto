"""
Git-versioned Second Brain safety layer (adapted from Javis OS server/git_brain.py, MIT License).

Guarantees:
- Cross-platform exclusive file lock (`BrainLock`: msvcrt on Windows, fcntl on POSIX)
- Text-only `.gitignore` allowlist (never commits media, raw logs, or secrets)
- Selective `commit_paths()` (never `git add -A` after baseline commit)
- One-tap undo (`revert_last_learn`) restricted strictly to `learn:` / `curator:` commits
  with dirty-file overlap protection so manual edits are never clobbered.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Literal

LEARN_COMMIT_PREFIXES = ("learn:", "curator:")

TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".rst", ".org",
    ".html", ".htm", ".css", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".xml", ".ini", ".cfg",
    ".canvas", ".base",
    ".py", ".js", ".mjs", ".ts", ".sh", ".bat", ".ps1", ".sql",
    ".svg",
}

TEXT_NAMES = {".gitignore", ".gitattributes", "LICENSE", "README"}

_GI_START = "# >>> citilap-brain managed block (do not edit inside)"
_GI_END = "# <<< end citilap-brain managed block"

_GITIGNORE_LINES = (
    [
        "# Only commit distilled text knowledge (never media, raw logs, or secrets).",
        "*",
        "!*/",
    ]
    + [f"!*{ext}" for ext in sorted(TEXT_EXTS)]
    + [f"!{name}" for name in sorted(TEXT_NAMES)]
    + [
        "",
        ".brain-learn.lock",
        ".javis-learn.lock",
        "Javis/learn-log/",
        "Javis/learn-staging/",
        "memory/conversations/",
        "*.tmp",
        "attachments/",
        "inbox/",
    ]
)

_GITIGNORE_BLOCK = "\n".join([_GI_START, *_GITIGNORE_LINES, _GI_END]) + "\n"


def _no_window_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0


def has_git() -> bool:
    return shutil.which("git") is not None


def _git_env() -> dict[str, str]:
    """Force C locale on git subprocesses so error matching is deterministic across OS locales."""
    return {**os.environ, "LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"}


def _git(root: str | Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_no_window_flags(),
        env=_git_env(),
    )


def is_git_checkout(root: str | Path) -> bool:
    try:
        if not (Path(root) / ".git").exists():
            return False
        res = _git(root, "rev-parse", "--is-inside-work-tree")
        return res.returncode == 0 and "true" in (res.stdout or "").lower()
    except Exception:
        return False


def ensure_gitignore(root: str | Path) -> bool:
    """Write or refresh the managed allowlist `.gitignore` block while preserving custom user lines."""
    try:
        gi = Path(root) / ".gitignore"
        current = gi.read_text(encoding="utf-8") if gi.exists() else ""
        custom_lines: list[str] = []
        in_block = False
        for line in current.splitlines():
            s = line.strip()
            if s == _GI_START:
                in_block = True
                continue
            if s == _GI_END:
                in_block = False
                continue
            if in_block:
                continue
            custom_lines.append(line)
        while custom_lines and not custom_lines[0].strip():
            custom_lines.pop(0)
        while custom_lines and not custom_lines[-1].strip():
            custom_lines.pop()
        updated = _GITIGNORE_BLOCK + (("\n" + "\n".join(custom_lines) + "\n") if custom_lines else "")
        if updated == current:
            return False
        gi.write_text(updated, encoding="utf-8", newline="\n")
        return True
    except OSError:
        return False


def ensure_git_repo(root: str | Path) -> dict[str, Any]:
    """Initialize brain folder as a local git repository if needed (idempotent, never pushes)."""
    root_path = Path(root)
    if not has_git():
        return {"ok": False, "created": False, "error": "git is not installed on this machine"}
    if is_git_checkout(root_path):
        changed = ensure_gitignore(root_path)
        dirty = bool((_git(root_path, "status", "--porcelain", "--", ".gitignore").stdout or "").strip())
        if changed or dirty:
            with BrainLock(root_path, timeout=2.0) as lk:
                if lk.acquired:
                    commit_paths(root_path, [".gitignore"], "chore: update brain .gitignore")
        return {"ok": True, "created": False}

    try:
        root_path.mkdir(parents=True, exist_ok=True)
        init_res = _git(root_path, "init")
        if init_res.returncode != 0:
            return {"ok": False, "created": False, "error": (init_res.stderr or "git init failed")[:200]}
        _git(root_path, "config", "user.email", "brain@citilap.local")
        _git(root_path, "config", "user.name", "CitiLap Second Brain")
        ensure_gitignore(root_path)
        _git(root_path, "add", ".gitignore")
        _git(root_path, "add", "-A")
        commit_res = _git(root_path, "commit", "-m", "chore: baseline second brain snapshot")
        return {"ok": True, "created": True, "commit": (commit_res.stdout or "")[:120]}
    except Exception as exc:
        return {"ok": False, "created": False, "error": f"{type(exc).__name__}: {exc}"}


def changed_paths(root: str | Path) -> list[str]:
    """Return uncommitted relative paths in the git working tree."""
    try:
        res = _git(root, "status", "--porcelain")
        out: list[str] = []
        for line in (res.stdout or "").splitlines():
            p = line[3:].strip() if len(line) > 3 else ""
            if " -> " in p:
                p = p.split(" -> ", 1)[1]
            if p:
                out.append(p.strip('"').replace("\\", "/"))
        return out
    except Exception:
        return []


def commit_paths(root: str | Path, paths: list[str], message: str) -> str | None:
    """Selectively stage ONLY the explicitly written paths and commit them."""
    if not paths or not is_git_checkout(root):
        return None
    try:
        norm_paths = [p.replace("\\", "/") for p in paths if p]
        add_res = _git(root, "add", "--", *norm_paths)
        if add_res.returncode != 0:
            return None
        commit_res = _git(root, "commit", "-m", message)
        if commit_res.returncode != 0:
            return None
        rev = _git(root, "rev-parse", "--short", "HEAD")
        return (rev.stdout or "").strip() or "committed"
    except Exception:
        return None


def list_learn_commits(root: str | Path, limit: int = 20) -> list[dict[str, Any]]:
    """List recent `learn:` / `curator:` commits with touched files for UI review & 1-tap undo."""
    if not is_git_checkout(root):
        return []
    try:
        res = _git(root, "log", "-n", str(limit * 3), "--pretty=format:%h\x1f%ct\x1f%s", "--name-only")
        if res.returncode != 0:
            return []
        out: list[dict[str, Any]] = []
        blocks = (res.stdout or "").split("\n\n")
        for blk in blocks:
            lines = [ln for ln in blk.splitlines() if ln.strip()]
            if not lines:
                continue
            head = lines[0].split("\x1f")
            if len(head) < 3:
                continue
            commit_hash, ts_raw, subject = head[0], head[1], head[2]
            if not any(subject.startswith(pref) for pref in LEARN_COMMIT_PREFIXES):
                continue
            files = [f.replace("\\", "/") for f in lines[1:]]
            out.append(
                {
                    "hash": commit_hash,
                    "ts": float(ts_raw or 0),
                    "subject": subject,
                    "files": files,
                }
            )
            if len(out) >= limit:
                break
        return out
    except Exception:
        return []


def revert_last_learn(root: str | Path) -> dict[str, Any]:
    """One-tap undo: `git revert --no-edit` the latest learn/curator commit safely under BrainLock."""
    if not is_git_checkout(root):
        return {"ok": False, "error": "Brain chưa được khởi tạo Git repository"}
    with BrainLock(root, timeout=15.0) as lk:
        if not lk.acquired:
            return {"ok": False, "error": "Không giành được BrainLock (đang có tiến trình ghi khác)"}
        try:
            commits = list_learn_commits(root, limit=1)
            if not commits:
                return {"ok": False, "error": "Chưa có commit tự học nào để hoàn tác"}
            latest = commits[0]
            target_files = set(latest.get("files") or [])
            overlap = [p for p in changed_paths(root) if p in target_files]
            if overlap:
                return {
                    "ok": False,
                    "error": f"Các file trong lần học gần nhất đang có chỉnh sửa chưa lưu: {overlap[:3]}",
                }
            res = _git(root, "revert", "--no-edit", str(latest["hash"]))
            if res.returncode != 0:
                _git(root, "revert", "--abort")
                return {"ok": False, "error": (res.stderr or "git revert failed")[:240]}
            try:
                from app.brain.graph_builder import invalidate_graph_cache
                from app.brain.vault import invalidate_vault_cache

                invalidate_graph_cache(root)
                invalidate_vault_cache(root)
            except Exception:
                pass
            return {
                "ok": True,
                "reverted": latest["hash"],
                "subject": latest["subject"],
                "files": latest["files"],
            }
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def move_to_trash(brain_dir: str | Path, trash_dir: str | Path, name: str) -> str | None:
    """Soft-delete a brain folder into local trash (retained for 30 days)."""
    src = Path(brain_dir)
    if not src.is_dir():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = Path(trash_dir) / f"{name}__{stamp}"
    idx = 1
    while dst.exists():
        dst = Path(trash_dir) / f"{name}__{stamp}-{idx}"
        idx += 1
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for _ in range(3):
        try:
            shutil.move(str(src), str(dst))
            return str(dst)
        except Exception as exc:
            last_err = exc
            time.sleep(0.2)
    if last_err is not None:
        raise last_err
    return None


class BrainLock:
    """Cross-platform exclusive file lock per brain folder (Windows msvcrt / POSIX fcntl)."""

    def __init__(self, root: str | Path, timeout: float = 15.0) -> None:
        self.path = Path(root) / ".brain-learn.lock"
        self.timeout = timeout
        self._fh: Any = None
        self._locked = False
        self.acquired = False

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "a+", encoding="utf-8")
        except OSError:
            return False
        deadline = time.time() + self.timeout
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl as _fcntl

                    fcntl_mod: Any = _fcntl
                    fcntl_mod.flock(self._fh.fileno(), fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                self._locked = True
                self.acquired = True
                return True
            except OSError:
                if time.time() >= deadline:
                    try:
                        self._fh.close()
                    except OSError:
                        pass
                    self._fh = None
                    self.acquired = False
                    return False
                time.sleep(0.15)

    def release(self) -> None:
        if not self._fh:
            return
        try:
            if self._locked:
                if sys.platform == "win32":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl as _fcntl

                    fcntl_mod: Any = _fcntl
                    fcntl_mod.flock(self._fh.fileno(), fcntl_mod.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            self._locked = False
            self.acquired = False

    def __enter__(self) -> "BrainLock":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> Literal[False]:
        self.release()
        return False
