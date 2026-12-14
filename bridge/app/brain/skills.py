"""
Skills Router for Second Brain (adapted from Javis OS server/skill_router.py, MIT License).

Canonical layout inside a brain:
- Enabled skill:  `<brain>/skills/<slug>/SKILL.md`
- Disabled skill: `<brain>/skills/.disabled/<slug>/SKILL.md`

Enforces Javis OS's hard description budget (<= 150 chars, no boilerplate openers) so
every skill routes cleanly into LLM prompts without bloating token budgets.
"""
from __future__ import annotations

import json
import re
import shutil
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)

SKILL_DESC_MAX = 150
SKILL_LIST_MAX = 30
SKILL_LIST_CHAR_BUDGET = 3500

_DESC_BOILERPLATE_RE = re.compile(
    r"^\s*(kích\s+hoạt\s+khi"
    r"|sử\s+dụng\s+skill\s+này\s+khi"
    r"|dùng\s+skill\s+này\s+khi"
    r"|skill\s+này\s+(dùng|được\s+dùng)"
    r"|use\s+this\s+skill\s+when"
    r"|activate\s+when)",
    re.IGNORECASE,
)


def valid_slug(slug: str) -> bool:
    cleaned = str(slug or "").strip()
    return bool(cleaned) and ".." not in cleaned and bool(_SLUG_RE.match(cleaned))


def validate_description(desc: str | None) -> str | None:
    """Return None if valid, or a Vietnamese validation error string if invalid."""
    cleaned = (desc or "").strip()
    if not cleaned:
        return None
    if len(cleaned) > SKILL_DESC_MAX:
        return (
            f"Mô tả skill dài {len(cleaned)} ký tự, vượt trần {SKILL_DESC_MAX} ký tự. "
            "Hãy rút gọn mô tả ngắn gọn năng lực cốt lõi, đưa ví dụ chi tiết vào thân bài."
        )
    if _DESC_BOILERPLATE_RE.match(cleaned):
        return (
            "Mô tả mở đầu bằng cụm sáo rỗng ('Kích hoạt khi...'). "
            "Hãy nêu thẳng năng lực, ví dụ: 'Tư vấn chọn laptop sinh viên theo ngành học và ngân sách.'"
        )
    return None


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Dependency-free safe YAML frontmatter parser for flat key/value and bracketed lists."""
    match = _FM_RE.match(text or "")
    if not match:
        return {}, (text or "").strip()
    raw_header, body = match.group(1), (match.group(2) or "").strip()
    meta: dict[str, Any] = {}
    for line in raw_header.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        k = key.strip()
        v = val.strip()
        if not k:
            continue
        if v.startswith('"') and v.endswith('"') and len(v) >= 2:
            try:
                meta[k] = json.loads(v)
                continue
            except Exception:
                meta[k] = v[1:-1]
                continue
        if v.startswith("'") and v.endswith("'") and len(v) >= 2:
            meta[k] = v[1:-1]
            continue
        if v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            meta[k] = [item.strip().strip("'\"") for item in inner.split(",") if item.strip()] if inner else []
            continue
        if v.lower() in ("true", "false"):
            meta[k] = v.lower() == "true"
            continue
        meta[k] = v
    return meta, body


def render_frontmatter(meta: dict[str, Any]) -> str:
    """Serialize simple YAML frontmatter safely with JSON-quoted strings for colons/Unicode."""
    lines = ["---"]
    for key, val in meta.items():
        if isinstance(val, bool):
            lines.append(f"{key}: {'true' if val else 'false'}")
        elif isinstance(val, list):
            items = ", ".join(str(x) for x in val)
            lines.append(f"{key}: [{items}]")
        elif val is None:
            lines.append(f"{key}: ")
        else:
            s = str(val)
            if any(ch in s for ch in (":", "#", '"', "\n")) or s.startswith(("-", " ")):
                lines.append(f"{key}: {json.dumps(s, ensure_ascii=False)}")
            else:
                lines.append(f"{key}: {s}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def is_learn_locked(meta: dict[str, Any]) -> bool:
    raw = meta.get("learn_lock")
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("true", "1", "yes", "on")


def _read_skill_meta(skill_md: Path) -> dict[str, Any]:
    try:
        stat = skill_md.stat()
        return _versioned_skill(skill_md, stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except OSError:
        return {"name": skill_md.parent.name, "description": "", "group": "Bán hàng", "meta": {}, "body": ""}


@lru_cache(maxsize=128)
def _versioned_skill(skill_md: Path, mtime: int, size: int, inode: int) -> dict[str, Any]:
    meta, body = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
    desc = str(meta.get("description") or "").strip()
    if not desc and body:
        desc = body.splitlines()[0].lstrip("# ").strip()[:SKILL_DESC_MAX]
    return {
        "name": str(meta.get("name") or skill_md.parent.name).strip(),
        "description": desc,
        "group": str(meta.get("group") or "Bán hàng").strip(),
        "meta": meta,
        "body": body,
    }


def list_skills(brain_root: str | Path) -> list[dict[str, Any]]:
    """List all enabled and disabled skills in `<brain_root>/skills/`."""
    root = Path(brain_root)
    base = root / "skills"
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    if base.is_dir():
        for entry in sorted(base.iterdir()):
            if entry.is_dir() and entry.name != ".disabled" and (entry / "SKILL.md").is_file():
                slug = entry.name
                seen.add(slug)
                info = _read_skill_meta(entry / "SKILL.md")
                out.append(
                    {
                        "slug": slug,
                        "name": info["name"],
                        "description": info["description"],
                        "group": info["group"],
                        "enabled": True,
                        "learn_lock": is_learn_locked(info["meta"]),
                        "origin": str(info["meta"].get("origin") or "user"),
                        "rel_path": f"skills/{slug}/SKILL.md",
                        "body": info["body"],
                    }
                )
        dis = base / ".disabled"
        if dis.is_dir():
            for entry in sorted(dis.iterdir()):
                if entry.is_dir() and (entry / "SKILL.md").is_file() and entry.name not in seen:
                    slug = entry.name
                    seen.add(slug)
                    info = _read_skill_meta(entry / "SKILL.md")
                    out.append(
                        {
                            "slug": slug,
                            "name": info["name"],
                            "description": info["description"],
                            "group": info["group"],
                            "enabled": False,
                            "learn_lock": is_learn_locked(info["meta"]),
                            "origin": str(info["meta"].get("origin") or "user"),
                            "rel_path": f"skills/.disabled/{slug}/SKILL.md",
                            "body": info["body"],
                        }
                    )
    return out


def list_enabled_skills(brain_root: str | Path) -> list[dict[str, Any]]:
    return [s for s in list_skills(brain_root) if s["enabled"]]


def toggle_skill(brain_root: str | Path, slug: str, *, enabled: bool) -> dict[str, Any]:
    """Enable or disable a skill by moving its folder between `skills/` and `skills/.disabled/`."""
    if not valid_slug(slug):
        raise ValueError(f"INVALID_SKILL_SLUG:{slug}")
    base = Path(brain_root) / "skills"
    active_dir = base / slug
    disabled_dir = base / ".disabled" / slug

    if enabled:
        if active_dir.is_dir():
            return {"ok": True, "slug": slug, "enabled": True, "changed": False}
        if not disabled_dir.is_dir():
            raise FileNotFoundError(f"SKILL_NOT_FOUND:{slug}")
        shutil.move(str(disabled_dir), str(active_dir))
        return {"ok": True, "slug": slug, "enabled": True, "changed": True}
    else:
        if disabled_dir.is_dir():
            return {"ok": True, "slug": slug, "enabled": False, "changed": False}
        if not active_dir.is_dir():
            raise FileNotFoundError(f"SKILL_NOT_FOUND:{slug}")
        disabled_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(active_dir), str(disabled_dir))
        return {"ok": True, "slug": slug, "enabled": False, "changed": True}


def save_skill(
    brain_root: str | Path,
    *,
    slug: str,
    name: str,
    description: str,
    body: str,
    group: str = "Bán hàng",
    origin: str = "owner_ui",
) -> Path:
    """Create or update an enabled skill after validating slug and description constraints."""
    clean_slug = slug.strip()
    if not valid_slug(clean_slug):
        raise ValueError(f"INVALID_SKILL_SLUG:{clean_slug}")
    clean_desc = description.strip()
    desc_err = validate_description(clean_desc)
    if desc_err:
        raise ValueError(desc_err)
    clean_body = body.strip()
    if not clean_body:
        raise ValueError("Nội dung skill không được để trống.")

    skill_dir = Path(brain_root) / "skills" / clean_slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"

    existing_meta: dict[str, Any] = {}
    if skill_md.is_file():
        existing_meta, _ = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))

    meta = {
        **existing_meta,
        "name": name.strip() or clean_slug,
        "description": clean_desc,
        "group": group.strip() or "Bán hàng",
        "origin": existing_meta.get("origin") or origin,
        "status": "active",
    }
    content = render_frontmatter(meta) + "\n" + clean_body + "\n"
    tmp = skill_md.with_suffix(".md.tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.replace(skill_md)
    return skill_md


def _fold_skill_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", (text or "").lower())
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").replace("đ", "d")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", no_marks)).strip()


def build_skill_router_block(brain_root: str | Path) -> str:
    """Build a budgeted prompt index of enabled CitiLap skills."""
    enabled = list_enabled_skills(brain_root)
    if not enabled:
        return ""
    lines: list[str] = []
    used = 0
    for sk in enabled[:SKILL_LIST_MAX]:
        desc = str(sk["description"]).replace("\n", " ")[:SKILL_DESC_MAX]
        line = f"- {sk['slug']} ({sk['name']}): {desc}"
        if lines and used + len(line) + 1 > SKILL_LIST_CHAR_BUDGET:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def match_relevant_skills(
    brain_root: str | Path,
    query: str,
    *,
    top_k: int = 2,
    max_body_chars: int = 1200,
) -> list[dict[str, Any]]:
    """
    Route a customer message or sales goal to the top matching enabled `SKILL.md` playbooks
    using accent-insensitive Vietnamese phrase + token scoring, returning bounded bodies so AI
    follows the exact CitiLap sales procedure without blowing prompt budgets.
    """
    norm_q = _fold_skill_text(query)
    if not norm_q:
        return []
    stop_words = {
        "em", "anh", "chi", "shop", "minh", "ban", "cho", "hoi",
        "co", "khong", "may", "laptop", "can", "mua", "khach",
    }
    tokens = [t for t in norm_q.split() if len(t) >= 2 and t not in stop_words]
    if not tokens:
        return []
    bigrams = [f"{tokens[i]} {tokens[i + 1]}" for i in range(len(tokens) - 1)]

    scored: list[tuple[float, dict[str, Any]]] = []
    for sk in list_enabled_skills(brain_root):
        hay_head = _fold_skill_text(f"{sk['slug']} {sk['name']} {sk['description']} {sk['group']}")
        hay_body = _fold_skill_text(str(sk.get("body") or ""))
        head_words = set(hay_head.split())
        body_words = set(hay_body.split())
        padded_head = f" {hay_head} "
        padded_body = f" {hay_body} "
        score = 0.0
        for bg in bigrams:
            if f" {bg} " in padded_head:
                score += 8.0
            elif f" {bg} " in padded_body:
                score += 2.0
        for tok in tokens:
            if tok in head_words:
                score += 4.0
            elif tok in body_words:
                score += 0.5
        if score >= 2.0:
            scored.append((score, sk))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["slug"]))
    out: list[dict[str, Any]] = []
    remaining = max(200, int(max_body_chars))
    for sc, sk in scored[: max(1, min(5, int(top_k)))]:
        body_clean = str(sk.get("body") or "").strip()[:remaining]
        if not body_clean:
            continue
        out.append(
            {
                "slug": sk["slug"],
                "name": sk["name"],
                "description": sk["description"],
                "score": round(sc, 2),
                "body": body_clean,
            }
        )
        remaining = max(200, remaining - len(body_clean))
    return out
