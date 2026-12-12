"""
Multi-Brain Obsidian-compatible Markdown Vault Manager (adapted from Javis OS, MIT License).

Layout inside `<brains_dir>/<brain_name>/`:
- `memory/MEMORY.md`       — always-loaded memory index with tiered budget cap
- `memory/facts/*.md`      — atomic durable facts (append-only, `superseded_by` lineage)
- `sources/*.md`           — raw ingested materials (SOPs, notes, exports)
- `wiki/*.md`              — distilled reusable knowledge connected by `[[wikilinks]]`
- `skills/<slug>/SKILL.md` — reusable sales/ops playbooks (`.disabled/` toggle)
- `agents/<slug>.md`       — specialized Sale personas & rules
- `Javis/learn-log/`       — daily self-learning & Curator Wiki LINT logs
"""
from __future__ import annotations

import re
import threading
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.autosale.brand_policy import CITILAP_BRAND
from app.brain.git_brain import (
    ensure_git_repo,
    is_git_checkout,
    list_learn_commits,
    move_to_trash,
)
from app.brain.graph_builder import build_graph, invalidate_graph_cache
from app.brain.skills import (
    build_skill_router_block,
    is_learn_locked,
    list_enabled_skills,
    list_skills,
    match_relevant_skills,
    parse_frontmatter,
)
from app.config import settings

_ILLEGAL_NAME_RE = re.compile(r'[:*?"<>|/\\]+')
_MEMORY_LINE_RE = re.compile(r"^(-\s*\[[^\]]+\]\([^)]+\))\s*-\s*(.+)$")
_VAULT_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{10,}|xai-[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{10,}"
    r"|ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|AIza[A-Za-z0-9_-]{30,})"
)

_vault_cache_lock = threading.Lock()
# root_str -> {rel_path: (mtime_ns, size, title, hay_title, hay_body, snippet, is_superseded)}
_vault_search_cache: dict[str, dict[str, tuple[int, int, str, str, str, str, bool]]] = {}
# root_str -> (mtime_ns, size, max_chars, rendered_str)
_memory_index_cache: dict[tuple[str, int], tuple[int, int, str]] = {}


def invalidate_vault_cache(brain_root: str | Path | None = None) -> None:
    """Invalidate in-memory search & MEMORY.md caches after any vault mutation."""
    with _vault_cache_lock:
        if brain_root is None:
            _vault_search_cache.clear()
            _memory_index_cache.clear()
            return
        key = str(Path(brain_root).resolve())
        _vault_search_cache.pop(key, None)
        for mk in [k for k in _memory_index_cache if k[0] == key]:
            _memory_index_cache.pop(mk, None)


def sanitize_brain_name(raw: str) -> str:
    """Clean a brain display/folder name (Javis OS rule: strip illegal chars, trim dots, max 60)."""
    cleaned = _ILLEGAL_NAME_RE.sub(" ", (raw or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:60]


def normalize_search_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", (text or "").lower())
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    no_marks = no_marks.replace("đ", "d")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", no_marks)).strip()


def get_brains_base_dir() -> Path:
    base = Path(settings.brains_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_default_brain_name() -> str:
    return sanitize_brain_name(settings.default_brain_name) or "CitiLap Default"


def get_brain_root(brain_name: str | None = None, *, auto_init: bool = True) -> Path:
    """Resolve and optionally scaffold the requested brain folder safely inside `brains_dir`."""
    base = get_brains_base_dir().resolve()
    target_name = sanitize_brain_name(brain_name or "") or get_default_brain_name()
    candidate = (base / target_name).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"INVALID_BRAIN_NAME:{brain_name!r}") from exc
    if auto_init and not candidate.exists():
        is_default = target_name == get_default_brain_name()
        ensure_brain_scaffold(candidate, seed_citilap=is_default)
    elif auto_init:
        ensure_brain_scaffold(candidate, seed_citilap=False)
    return candidate


def list_brains() -> list[dict[str, Any]]:
    """List all available Second Brains in `brains_dir`, ensuring the default brain exists."""
    base = get_brains_base_dir()
    default_name = get_default_brain_name()
    default_root = get_brain_root(default_name, auto_init=True)
    _ = default_root

    brains: list[dict[str, Any]] = []
    for entry in sorted(base.iterdir(), key=lambda p: (p.name != default_name, p.name.lower())):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        md_count = sum(
            1
            for p in entry.rglob("*.md")
            if not any(part.startswith(".") for part in p.relative_to(entry).parts)
        )
        brains.append(
            {
                "name": entry.name,
                "is_default": entry.name == default_name,
                "note_count": md_count,
                "is_git": is_git_checkout(entry),
            }
        )
    return brains


def create_brain(name: str, *, seed_citilap: bool = False) -> dict[str, Any]:
    clean = sanitize_brain_name(name)
    if not clean:
        raise ValueError("Tên brain không hợp lệ.")
    base = get_brains_base_dir().resolve()
    target = (base / clean).resolve()
    target.relative_to(base)
    if target.exists():
        raise ValueError(f"Brain '{clean}' đã tồn tại.")
    ensure_brain_scaffold(target, seed_citilap=seed_citilap)
    invalidate_graph_cache(target)
    return {"ok": True, "name": clean, "path": str(target)}


def delete_brain(name: str, *, confirm_name: str) -> dict[str, Any]:
    """Soft-delete a non-default brain into `<brains_dir>/.brain-trash` (Javis OS 30-day safety net)."""
    clean = sanitize_brain_name(name)
    default_name = get_default_brain_name()
    if not clean or clean == default_name:
        raise ValueError("Không thể xóa Brain mặc định (não khởi đầu).")
    if (confirm_name or "").strip() != clean:
        raise ValueError("Tên xác nhận không khớp — đã hủy xóa brain.")
    base = get_brains_base_dir().resolve()
    target = (base / clean).resolve()
    target.relative_to(base)
    if not target.is_dir():
        raise FileNotFoundError(f"Không tìm thấy brain '{clean}'.")
    trash_dir = base / ".brain-trash"
    moved = move_to_trash(target, trash_dir, clean)
    invalidate_graph_cache(target)
    return {"ok": True, "name": clean, "trash_path": moved}


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


def resolve_vault_file(brain_root: Path, rel_path: str) -> Path:
    """Safely resolve a relative path strictly inside `brain_root` (blocks traversal & hidden dirs)."""
    clean_rel = (rel_path or "").replace("\\", "/").strip().lstrip("/")
    if not clean_rel or ".." in clean_rel.split("/"):
        raise ValueError(f"INVALID_VAULT_PATH:{rel_path!r}")
    first_seg = clean_rel.split("/", 1)[0]
    if first_seg.startswith("."):
        raise ValueError(f"HIDDEN_VAULT_PATH_FORBIDDEN:{rel_path!r}")
    root_resolved = brain_root.resolve()
    target = (root_resolved / clean_rel).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"VAULT_PATH_ESCAPE:{rel_path!r}") from exc
    return target


def list_vault_files(brain_root: Path, *, folder: str | None = None) -> list[dict[str, Any]]:
    """List markdown files inside the brain vault grouped cleanly by top-level folder."""
    files: list[dict[str, Any]] = []
    if not brain_root.is_dir():
        return files
    clean_folder = (folder or "").strip().strip("/").lower()
    for p in sorted(brain_root.rglob("*.md")):
        rel_parts = p.relative_to(brain_root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        rel = "/".join(rel_parts)
        top = rel_parts[0] if len(rel_parts) > 1 else "root"
        if clean_folder and top.lower() != clean_folder:
            continue
        try:
            st = p.stat()
            size = st.st_size
            mtime = int(st.st_mtime)
        except OSError:
            size, mtime = 0, 0
        files.append(
            {
                "rel_path": rel,
                "name": p.name,
                "stem": p.stem,
                "folder": top,
                "size": size,
                "mtime": mtime,
            }
        )
    return files


def read_vault_file(brain_root: Path, rel_path: str) -> dict[str, Any]:
    fp = resolve_vault_file(brain_root, rel_path)
    if not fp.is_file():
        raise FileNotFoundError(f"VAULT_FILE_NOT_FOUND:{rel_path}")
    content = fp.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_frontmatter(content)
    return {
        "ok": True,
        "rel_path": fp.relative_to(brain_root.resolve()).as_posix(),
        "name": fp.name,
        "content": content,
        "meta": meta,
        "body": body,
        "size": len(content.encode("utf-8")),
    }


def write_vault_file(brain_root: Path, rel_path: str, content: str) -> dict[str, Any]:
    clean_rel = (rel_path or "").replace("\\", "/").strip().lstrip("/")
    if not clean_rel.endswith(".md"):
        clean_rel = f"{clean_rel}.md"
    if _VAULT_SECRET_RE.search(content or ""):
        raise ValueError("Phát hiện khóa bí mật (API key/token) trong nội dung — đã chặn lưu vào Second Brain.")
    fp = resolve_vault_file(brain_root, clean_rel)
    atomic_write_text(fp, content.rstrip("\r\n") + "\n")
    invalidate_graph_cache(brain_root)
    invalidate_vault_cache(brain_root)
    rel_out = fp.relative_to(brain_root.resolve()).as_posix()
    return {"ok": True, "rel_path": rel_out, "size": fp.stat().st_size}


def delete_vault_file(brain_root: Path, rel_path: str) -> dict[str, Any]:
    fp = resolve_vault_file(brain_root, rel_path)
    rel_norm = fp.relative_to(brain_root.resolve()).as_posix()
    if rel_norm.lower() in ("memory/memory.md", "wiki/index.md"):
        raise ValueError("Không thể xóa file chỉ mục cốt lõi của Second Brain.")
    if not fp.is_file():
        raise FileNotFoundError(f"VAULT_FILE_NOT_FOUND:{rel_path}")
    fp.unlink()
    invalidate_graph_cache(brain_root)
    invalidate_vault_cache(brain_root)
    return {"ok": True, "deleted": rel_norm}


def read_memory_index(brain_root: Path, *, max_chars: int | None = None) -> str:
    """
    Read `memory/MEMORY.md` with Javis OS tiered compression when exceeding `max_chars`:
    Tier 0: full text -> Tier 1: desc <= 100 -> Tier 2: desc <= 60 -> Tier 3: links only -> Tier 4: cap lines.
    Cached in memory by `(mtime_ns, size)` for sub-millisecond prompt building.
    """
    budget = max_chars if max_chars is not None else int(settings.brain_memory_index_max_chars)
    mem_file = brain_root / "memory" / "MEMORY.md"
    if not mem_file.is_file():
        return ""
    try:
        st = mem_file.stat()
    except OSError:
        return ""
    cache_key = (str(brain_root.resolve()), budget)
    with _vault_cache_lock:
        cached = _memory_index_cache.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

    raw = mem_file.read_text(encoding="utf-8", errors="replace").strip()
    if len(raw) <= budget:
        with _vault_cache_lock:
            _memory_index_cache[cache_key] = (st.st_mtime_ns, st.st_size, raw)
        return raw

    lines = raw.splitlines()
    for desc_cap in (100, 60, 0):
        shrunk: list[str] = []
        for ln in lines:
            m = _MEMORY_LINE_RE.match(ln.strip())
            if not m:
                shrunk.append(ln)
                continue
            head, desc = m.group(1), m.group(2).strip()
            if desc_cap == 0:
                shrunk.append(head)
            else:
                short = desc[:desc_cap].rstrip() + ("..." if len(desc) > desc_cap else "")
                shrunk.append(f"{head} - {short}")
        candidate = "\n".join(shrunk)
        if len(candidate) <= budget:
            with _vault_cache_lock:
                _memory_index_cache[cache_key] = (st.st_mtime_ns, st.st_size, candidate)
            return candidate

    # Final tier: keep as many lines as fit and point to memory/facts/
    kept: list[str] = []
    used = 0
    for idx, ln in enumerate(lines):
        if used + len(ln) + 1 > budget - 140:
            remaining = len(lines) - idx
            kept.append(f"\n...(còn {remaining} dòng ký ức trong `memory/facts/` chưa liệt kê)...")
            break
        kept.append(ln)
        used += len(ln) + 1
    out = "\n".join(kept)
    with _vault_cache_lock:
        _memory_index_cache[cache_key] = (st.st_mtime_ns, st.st_size, out)
    return out


def _get_indexed_vault_entries(brain_root: Path) -> list[tuple[str, str, str, str, str, str, bool]]:
    """
    Incremental `(mtime_ns, size)` cache for vault markdown notes.
    Returns `(rel_path, folder, title, hay_title, hay_body, snippet, is_superseded)`.
    """
    if not brain_root.is_dir():
        return []
    root_key = str(brain_root.resolve())
    with _vault_cache_lock:
        prev_map = dict(_vault_search_cache.get(root_key) or {})

    next_map: dict[str, tuple[int, int, str, str, str, str, bool]] = {}
    entries: list[tuple[str, str, str, str, str, str, bool]] = []
    for p in sorted(brain_root.rglob("*.md")):
        rel_parts = p.relative_to(brain_root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        rel = "/".join(rel_parts)
        if rel.startswith("Javis/learn-log/"):
            continue
        top = rel_parts[0] if len(rel_parts) > 1 else "root"
        try:
            st = p.stat()
        except OSError:
            continue
        cached = prev_map.get(rel)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            next_map[rel] = cached
            entries.append((rel, top, cached[2], cached[3], cached[4], cached[5], cached[6]))
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = parse_frontmatter(raw)
        title = str(meta.get("name") or meta.get("title") or p.stem)
        sup_val = str(meta.get("superseded_by") or "").strip()
        is_superseded = bool(sup_val and sup_val not in ("''", '""', "null", "~"))
        hay_title = normalize_search_text(title)
        hay_body = normalize_search_text(body)
        snippet = " ".join(body.split())[:260]
        rec = (st.st_mtime_ns, st.st_size, title, hay_title, hay_body, snippet, is_superseded)
        next_map[rel] = rec
        entries.append((rel, top, title, hay_title, hay_body, snippet, is_superseded))

    with _vault_cache_lock:
        _vault_search_cache[root_key] = next_map
    return entries


def search_brain(brain_root: Path, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
    """Accent-insensitive keyword + phrase search across memory/facts, wiki, skills, and sources (skips superseded facts)."""
    norm_q = normalize_search_text(query)
    if not norm_q:
        return []
    tokens = [tok for tok in norm_q.split() if len(tok) >= 2]
    if not tokens:
        tokens = [norm_q]

    scored: list[tuple[float, dict[str, Any]]] = []
    for rel, folder, title, hay_title, hay_body, snippet, is_superseded in _get_indexed_vault_entries(brain_root):
        if is_superseded:
            continue
        score = 0.0
        if norm_q in hay_title:
            score += 8.0
        if norm_q in hay_body:
            score += 4.0
        for tok in tokens:
            if tok in hay_title:
                score += 3.0
            if tok in hay_body:
                score += 1.0
        if score <= 0:
            continue

        # Boost curated knowledge (memory & wiki) over raw sources
        if rel.startswith("memory/"):
            score *= 1.25
        elif rel.startswith("wiki/"):
            score *= 1.15
        elif rel.startswith("skills/"):
            score *= 1.1

        scored.append(
            (
                score,
                {
                    "rel_path": rel,
                    "folder": folder,
                    "title": title,
                    "score": round(score, 2),
                    "snippet": snippet,
                },
            )
        )

    scored.sort(key=lambda pair: (-pair[0], pair[1]["rel_path"]))
    return [row for _, row in scored[: max(1, min(30, limit))]]


def read_persona_playbook(brain_root: Path, persona_id: str | None, *, max_chars: int = 900) -> str:
    """Read the Sale persona playbook (`agents/<persona_id>.md`) if present."""
    clean_pid = re.sub(r"[^A-Za-z0-9_-]", "", str(persona_id or "").strip())
    if not clean_pid:
        return ""
    fp = brain_root / "agents" / f"{clean_pid}.md"
    if not fp.is_file():
        return ""
    try:
        raw = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    meta, body = parse_frontmatter(raw)
    header = str(meta.get("name") or clean_pid).strip()
    role = str(meta.get("role") or "").strip()
    prefix = f"[{header}" + (f" — {role}]" if role else "]")
    return f"{prefix}\n{body.strip()}"[: max(100, int(max_chars))]


def build_brain_prompt_context(
    brain_name: str | None = None,
    *,
    query: str = "",
    persona_id: str | None = None,
) -> str:
    """
    Build a concise Second Brain grounding block (`MEMORY.md` + Sale persona voice +
    matched `SKILL.md` playbooks + top non-superseded Wiki/Memory matches) for CitiLap AI prompts
    while keeping Truth Guardrail supreme for laptop prices/specs.
    """
    root = get_brain_root(brain_name, auto_init=True)
    parts: list[str] = []
    mem = read_memory_index(root, max_chars=3600)
    if mem:
        parts.append("### BỘ NHỚ DÀI HẠN CITILAP (MEMORY.md)\n" + mem)
    if persona_id:
        persona_txt = read_persona_playbook(root, persona_id, max_chars=800)
        if persona_txt:
            parts.append("### PHONG CÁCH CHUYÊN VIÊN SALE ĐANG PHỤ TRÁCH\n" + persona_txt)
    skills_block = build_skill_router_block(root)
    if skills_block:
        parts.append("### DANH MỤC KỸ NĂNG BÁN HÀNG ĐANG BẬT (SKILLS)\n" + skills_block)
    if query.strip():
        matched_skills = match_relevant_skills(root, query.strip(), top_k=2, max_body_chars=1100)
        if matched_skills:
            sk_blocks = [
                f"#### Playbook `{ms['slug']}` ({ms['name']})\n{ms['body']}"
                for ms in matched_skills
            ]
            parts.append("### PLAYBOOK KỸ NĂNG ÁP DỤNG CHO TÌNH HUỐNG NÀY\n" + "\n\n".join(sk_blocks))
        hits = search_brain(root, query.strip(), limit=3)
        if hits:
            hit_lines = [f"- [{h['title']}]({h['rel_path']}): {h['snippet']}" for h in hits]
            parts.append("### TRI THỨC WIKI LIÊN QUAN\n" + "\n".join(hit_lines))
    return "\n\n".join(parts)


def build_deep_autonomous_brain_context(
    brain_name: str | None = None,
    *,
    conversation_context: str = "",
    persona_id: str | None = None,
    max_chars: int = 16000,
) -> str:
    """
    Build the full, un-filtered Second Brain cognitive knowledge base for autonomous chat AI:
    - Always-on `MEMORY.md` facts & brand grounding.
    - Active Sale persona tone/voice (`agents/<persona_id>.md`) as stylistic inspiration.
    - ALL enabled `SKILL.md` playbooks (deep cognitive & sales skills prioritized first) so brief or
      ambiguous customer replies NEVER suffer from single-message keyword blind spots.
    - Targeted Wiki sections + real human Sale golden examples (`Tinh-hoa-Sale-Thuc-chien.md`).
    """
    root = get_brain_root(brain_name, auto_init=True)
    budget = max(2000, int(max_chars))
    parts: list[str] = []

    mem = read_memory_index(root, max_chars=min(3600, budget // 4))
    if mem:
        parts.append("### BỘ NHỚ CỐT LÕI CITILAP (MEMORY.md)\n" + mem)

    if persona_id:
        persona_txt = read_persona_playbook(root, persona_id, max_chars=900)
        if persona_txt:
            parts.append("### TÔNG GIỌNG SALE PHỤ TRÁCH (THAM KHẢO PHONG CÁCH)\n" + persona_txt)

    enabled_skills = list_enabled_skills(root)
    if enabled_skills:
        matched_slugs: list[str] = []
        if conversation_context.strip():
            matched = match_relevant_skills(root, conversation_context.strip(), top_k=4, max_body_chars=2400)
            matched_slugs = [str(m["slug"]) for m in matched]

        def _skill_rank(sk: dict[str, Any]) -> tuple[int, int, str]:
            slug = str(sk.get("slug") or "")
            if slug in matched_slugs:
                return (0, matched_slugs.index(slug), slug)
            if str(sk.get("group") or "") == "Tư duy Sâu":
                return (1, 0, slug)
            return (2, 0, slug)

        ordered_skills = sorted(enabled_skills, key=_skill_rank)
        skill_budget = min(9500, int(budget * 0.6))
        sk_used = 0
        sk_blocks: list[str] = []
        for sk in ordered_skills:
            body_txt = str(sk.get("body") or "").strip()
            if not body_txt:
                continue
            cap_each = 2200 if str(sk.get("group") or "") == "Tư duy Sâu" or sk["slug"] in matched_slugs else 750
            block = f"#### Skill `{sk['slug']}` — {sk['name']} ({sk['group']})\n{body_txt[:cap_each]}"
            if sk_blocks and sk_used + len(block) + 2 > skill_budget:
                # Still include concise summary line for remaining skills so none are invisible
                short_line = f"- Skill `{sk['slug']}` ({sk['name']}): {sk['description']}"
                if sk_used + len(short_line) + 1 <= skill_budget:
                    sk_blocks.append(short_line)
                    sk_used += len(short_line) + 1
                continue
            sk_blocks.append(block)
            sk_used += len(block) + 2
        if sk_blocks:
            parts.append("### HỆ THỐNG TƯ DUY & KỸ NĂNG SALE CHUYÊN SÂU (TOÀN QUYỀN VẬN DỤNG)\n" + "\n\n".join(sk_blocks))

    wiki_query = conversation_context.strip() or "tư vấn tâm lý phần cứng bảo hành ship cod trả góp"
    wiki_res = query_wiki_sections(root, wiki_query, max_chars=2400)
    wiki_txt = str(wiki_res.get("text") or "").strip()
    if wiki_txt:
        parts.append("### TRI THỨC WIKI CHUYÊN SÂU\n" + wiki_txt)

    golden_fp = root / "wiki" / "Tinh-hoa-Sale-Thuc-chien.md"
    if golden_fp.is_file():
        try:
            _gm, golden_body = parse_frontmatter(golden_fp.read_text(encoding="utf-8", errors="replace"))
            golden_clean = golden_body.strip()[:1200]
            if golden_clean:
                parts.append("### KINH NGHIỆM THỰC CHIẾN TỪ SALE CITILAP\n" + golden_clean)
        except OSError:
            pass

    assembled = "\n\n".join(parts)
    return assembled[:budget]


def get_brain_stats(brain_root: Path) -> dict[str, Any]:
    facts_dir = brain_root / "memory" / "facts"
    wiki_dir = brain_root / "wiki"
    sources_dir = brain_root / "sources"
    agents_dir = brain_root / "agents"
    mem_idx = brain_root / "memory" / "MEMORY.md"

    facts_count = len(list(facts_dir.glob("*.md"))) if facts_dir.is_dir() else 0
    wiki_count = (
        sum(
            1
            for p in wiki_dir.glob("*.md")
            if p.stem.lower() not in ("index", "log") and not p.stem.startswith("_")
        )
        if wiki_dir.is_dir()
        else 0
    )
    sources_count = len(list(sources_dir.glob("*.md"))) if sources_dir.is_dir() else 0
    agents_count = len(list(agents_dir.glob("*.md"))) if agents_dir.is_dir() else 0
    skills_all = list_skills(brain_root)
    skills_enabled = sum(1 for s in skills_all if s["enabled"])

    mem_bytes = 0
    mem_lines = 0
    if mem_idx.is_file():
        raw_mem = mem_idx.read_text(encoding="utf-8", errors="replace")
        mem_bytes = len(raw_mem.encode("utf-8"))
        mem_lines = len(raw_mem.splitlines())

    graph = build_graph([str(brain_root)], include_orphans=True)
    learn_commits = list_learn_commits(brain_root, limit=50)

    return {
        "brain_name": brain_root.name,
        "facts_count": facts_count,
        "wiki_count": wiki_count,
        "sources_count": sources_count,
        "skills_enabled": skills_enabled,
        "skills_total": len(skills_all),
        "agents_count": agents_count,
        "memory_index_bytes": mem_bytes,
        "memory_index_lines": mem_lines,
        "memory_index_warn": mem_lines > 150,
        "is_git": is_git_checkout(brain_root),
        "learn_commits_count": len(learn_commits),
        "graph_nodes": graph["stats"]["total_notes"],
        "graph_links": graph["stats"]["total_links"],
        "graph_orphans": graph["stats"]["orphans"],
    }


def ensure_brain_scaffold(brain_root: Path, *, seed_citilap: bool = False) -> None:
    """Ensure standard Javis OS Second Brain directories exist and optionally seed CitiLap knowledge."""
    for sub in (
        "memory/facts",
        "sources",
        "wiki",
        "skills",
        "agents",
        "Javis/learn-log",
    ):
        (brain_root / sub).mkdir(parents=True, exist_ok=True)

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    mem_file = brain_root / "memory" / "MEMORY.md"
    wiki_index = brain_root / "wiki" / "index.md"
    wiki_log = brain_root / "wiki" / "log.md"
    open_q = brain_root / "wiki" / "_open-questions.md"

    if not mem_file.exists():
        atomic_write_text(
            mem_file,
            "# MEMORY.md — Chỉ mục Bộ nhớ Dài hạn\n\n"
            "File này nạp vào ngữ cảnh của AI Giám đốc & Trợ lý bán hàng. "
            "Mỗi dòng trỏ tới một ký ức nguyên tử trong `memory/facts/`.\n\n",
        )
    if not wiki_index.exists():
        atomic_write_text(
            wiki_index,
            "# Wiki Index — Bản đồ Tri thức Bán hàng CitiLap\n\n"
            "Các khái niệm, kịch bản xử lý từ chối và quy trình chưng cất liên kết bằng `[[wikilink]]`.\n\n"
            "## Nền tảng & Chính sách\n",
        )
    if not wiki_log.exists():
        atomic_write_text(wiki_log, f"# Wiki Log\n\n- [{today}] Khởi tạo Second Brain.\n")
    if not open_q.exists():
        atomic_write_text(
            open_q,
            "# Câu hỏi mở & Mục chờ xác minh\n\n"
            "Tri thức AI tự suy luận chưa có nguồn hoặc phát hiện mâu thuẫn sẽ được giữ tại đây "
            "để chủ shop kiểm chứng (chống tự đầu độc bộ nhớ).\n",
        )

    if seed_citilap and not any((brain_root / "memory" / "facts").glob("*.md")):
        _seed_citilap_default_knowledge(brain_root, today)
    elif brain_root.name == get_default_brain_name():
        _ensure_persona_playbooks_seeded(brain_root, today)
        _ensure_deep_sales_brain_seeded(brain_root, today)

    if not is_git_checkout(brain_root):
        ensure_git_repo(brain_root)


def _persona_seed_entries(today: str) -> list[tuple[str, str]]:
    return [
        (
            "ai-sales-director",
            f"---\nname: AI Giám đốc Kinh doanh CitiLap\nrole: Điều phối kho, khớp ngược khách cũ, tối ưu ROI Group\ncreated: {today}\n---\n\n"
            "## Nguyên tắc cốt lõi\n"
            "- Luôn đọc [[citilap-truth-guardrail]] trước mọi đề xuất.\n"
            "- Tận dụng [[Xu-ly-Phan-doi-Gia]] và [[Kich-ban-Chot-don-Messenger]] khi tạo nháp hỏi thăm.\n"
            "- Tuyệt đối tôn trọng `STOP_ALL` và khóa `HUMAN_ACTIVE`.\n",
        ),
        (
            "sale_1",
            f"---\nname: Sale 1 — Thân thiện, Nhiệt tình & Chốt sớm\nrole: Tư vấn đơn giản, gần gũi, báo đúng mã và chốt xem máy nhanh\ncreated: {today}\n---\n\n"
            "## Giọng văn & Nhịp tư vấn\n"
            "- Nhiệt tình, tự nhiên ('Dạ em - anh/chị' hoặc 'mình - bạn'), trả lời ngắn gọn dễ hiểu — không dùng thuật ngữ rối.\n"
            "- Báo thẳng đúng mã khách hỏi + giá chuẩn Catalog, rồi chốt nhẹ bằng 1 câu hỏi đơn giản (gửi ảnh thật/video hay ghé showroom/ship COD đồng kiểm).\n"
            "- Luôn nhắc ngắn quyền lợi kiểm định 12 bước & 1 đổi 1 trong 7 ngày [[Chinh-sach-Bao-hanh-CitiLap]].\n",
        ),
        (
            "sale_2",
            f"---\nname: Sale 2 — Kỹ thuật Dễ hiểu & Săn máy Chuẩn\nrole: Giải thích đơn giản hiệu năng CPU/VGA, báo đúng mã & chốt test máy\ncreated: {today}\n---\n\n"
            "## Giọng văn & Nhịp tư vấn\n"
            "- Nhiệt tình, nói rõ điểm mạnh thực tế (làm đồ họa, game, văn phòng mượt thế nào) bằng ngôn ngữ đơn giản.\n"
            "- Báo đúng mã/năm khách hỏi từ Catalog, trung thực về pin theo [[Kiem-tra-Pin-va-Ngoai-hinh]].\n"
            "- Chốt nhanh bằng lời mời xem video test thực tế hoặc ghé showroom trải nghiệm.\n",
        ),
        (
            "sale_3",
            f"---\nname: Sale 3 — Nhiệt tình, Đơn giản & Chốt đơn Sớm\nrole: Tư vấn rõ ràng, thân thiện, bám sát đúng mã khách cần để chốt hẹn nhanh\ncreated: {today}\n---\n\n"
            "## Giọng văn & Nhịp tư vấn\n"
            "- Xưng hô 'Dạ em - anh/chị', mở lời thân thiện nhiệt tình, đi thẳng vào đúng mã máy & giá niêm yết.\n"
            "- Ngắn gọn 2–3 ý rõ ràng, luôn chốt cuối tin bằng lời mời gửi ảnh thật/video, ghé showroom hoặc Ship COD mở hộp đồng kiểm [[Quy-trinh-Ship-COD-Dong-kiem]].\n",
        ),
        (
            "sale_4",
            f"---\nname: Sale 4 — Nhanh gọn, Năng lượng cao & Chốt giữ suất\nrole: Phản hồi tốc độ cao, bắt đúng mã/tầm tiền và chốt lịch giữ máy\ncreated: {today}\n---\n\n"
            "## Giọng văn & Nhịp tư vấn\n"
            "- Nhiệt tình, trực diện, báo thẳng cấu hình + giá chuẩn đang sẵn kho (`CON_HANG`).\n"
            "- Mời khách chốt ngay qua showroom test trực tiếp hoặc đặt Ship COD đồng kiểm tận nhà.\n",
        ),
        (
            "sale_5",
            f"---\nname: Sale 5 — Ân cần, Tận tâm & Chốt đơn An toàn\nrole: Tạo niềm tin tối đa cho khách ở xa bằng video thật và Ship COD đồng kiểm\ncreated: {today}\n---\n\n"
            "## Giọng văn & Nhịp tư vấn\n"
            "- Ân cần, nhiệt tình, giải đáp đơn giản dễ hiểu kèm chính sách [[Chinh-sach-Bao-hanh-CitiLap]] và [[Quy-trinh-Ship-COD-Dong-kiem]].\n"
            "- Chủ động đề nghị quay video cận cảnh + bật nguồn kiểm tra thông số trước khi gửi.\n",
        ),
    ]


def _ensure_persona_playbooks_seeded(brain_root: Path, today: str) -> None:
    """Idempotently backfill missing `agents/sale_*.md` persona playbooks without touching existing files."""
    agents_dir = brain_root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    wrote = False
    for slug, content in _persona_seed_entries(today):
        fp = agents_dir / f"{slug}.md"
        if not fp.exists():
            atomic_write_text(fp, content)
            wrote = True
    if wrote:
        invalidate_vault_cache(brain_root)


def _deep_cognitive_skills_and_wiki(today: str) -> tuple[list[tuple[str, str, str, str, str]], tuple[str, str, str]]:
    """
    Deep cognitive sales skills + architectural wiki page (zero hardcoded prices).
    Provides AI with deep buyer psychology, hardware reasoning, incoming stock strategy,
    trust/finance framing, and self-managed long-horizon conversation context.
    """
    skills: list[tuple[str, str, str, str, str]] = [
        (
            "tu-duy-sau-tam-ly-khach-mua",
            "Tư duy Sâu & Đọc Vị Tâm Lý Khách Mua Laptop",
            "Phân tích ẩn ý sau tin nhắn ngắn, nhận diện nhóm tâm lý người mua và tự điều chỉnh nhịp tư vấn linh hoạt.",
            "Tư duy Sâu",
            "## Tư duy nền tảng\n"
            "Khách nhắn Messenger/Zalo thường nói rất ngắn hoặc vòng vo vì bận, ngại hỏi sâu, hoặc chưa biết cách diễn đạt nhu cầu kỹ thuật. "
            "Là một chuyên gia tư vấn thực thụ, hãy đọc **ý nghĩa ẩn sau câu chữ** trong toàn bộ mạch hội thoại thay vì trả lời bề mặt.\n\n"
            "## Giải mã tín hiệu tâm lý qua tin nhắn ngắn\n"
            "- **\"vâng ạ\" / \"ok\" / \"à thế à\"**: Thường không phải dấu hiệu kết thúc, mà là khách đang tiêu hóa thông tin, hơi khựng vì chưa thấy đúng thứ mình kỳ vọng, hoặc chờ bạn gợi mở thêm giá trị.\n"
            "- **\"để anh xem thêm\" / \"cân nhắc thêm\"**: Ẩn chứa một băn khoăn chưa nói ra (chênh ngân sách, lo chất lượng/pin máy qua sử dụng, sợ mua nhầm cấu hình, hoặc đang so sánh với chỗ khác). Đừng hối thúc hay hỏi dồn — hãy khéo léo mở đường nhẹ nhàng để khách thoải mái chia sẻ điều còn lăn tăn.\n"
            "- **\"còn mẫu nào khác không\"**: Gợi ý trước chưa chạm đúng gu thẩm mỹ, phân khúc hiệu năng hoặc tầm tiền. Cần đối chiếu lại điều khách thích/không thích từ những gì vừa xem để đổi góc tiếp cận hợp lý hơn.\n"
            "- **Khách nhắc lại cùng 1 tên mã nhiều lần**: Khách đã \"kết\" mẫu đó (vì ngoại hình, tên tuổi, review bạn bè). Hãy tôn trọng sở thích đó trước, giải quyết thấu đáo mọi câu hỏi quanh đúng mã đó rồi mới khéo mở thêm phương án dự phòng.\n\n"
            "## 4 nhóm người mua & cách bắt nhịp\n"
            "1. **Người mua thực dụng (Sinh viên / Văn phòng)**: Cần dễ hiểu, gọn nhẹ, bền, pin ổn, không cần thông số quá rắc rối — nói rõ máy dùng mượt những việc gì.\n"
            "2. **Dân kỹ thuật / Game / Đồ họa**: Quan tâm CPU đời mấy, GPU RTX gì, VRAM/TGP, độ phủ màu màn hình, tần số quét, khả năng nâng RAM/SSD — trả lời có chiều sâu kỹ thuật, chính xác.\n"
            "3. **Khách kỹ tính / Sợ rủi ro mua online**: Cần minh bạch kiểm định 12 bước, ảnh/video quay thực tế chưa chỉnh sửa, Ship COD đồng kiểm bật nguồn, bảo hành 1 đổi 1 theo [[Kien-truc-Tu-duy-Sale-Sau]].\n"
            "4. **Khách cần chốt gấp**: Nói thẳng mã sẵn kho giao nhanh/test trực tiếp tại showroom để tiết kiệm thời gian.\n",
        ),
        (
            "phan-tich-phan-cung-chuyen-sau",
            "Phân tích Chuyên sâu Phần cứng & Khớp Nhu cầu Thực tế",
            "Đối chiếu kiến trúc CPU, GPU, TGP, RAM/SSD, màn hình và tản nhiệt với từng tác vụ học tập, văn phòng, code, CAD, AI, game.",
            "Tư duy Sâu",
            "## Nguyên lý khớp cấu hình không máy móc\n"
            "Đừng chỉ đọc vẹt thông số trong kho — hãy giải thích **vì sao linh kiện đó hợp với công việc của khách** bằng ngôn ngữ tự nhiên:\n\n"
            "### 1. Kiến trúc CPU & đồ họa tích hợp (iGPU)\n"
            "- **Dòng U / Core Ultra tiết kiệm điện**: Tối ưu pin, mát máy, nhẹ — lý tưởng cho Word, Excel nhiều sheet, Kế toán, trình duyệt chục tab, di chuyển liên tục.\n"
            "- **Dòng P / HS / Ryzen R7-7840HS / 8845H (iGPU Radeon 780M)**: Điểm ngọt giữa pin khá và sức mạnh đa nhân + đồ họa tích hợp khỏe (edit CapCut, Figma, code Docker nhẹ, game eSports không cần card rời cồng kềnh).\n"
            "- **Dòng H / HX hiệu năng cao**: Xung nhịp & công suất lớn (Legion, ROG, Precision) cho render, mô phỏng, compile code nặng, đa nhiệm nặng kéo dài.\n\n"
            "### 2. Card đồ họa rời (GPU) & tản nhiệt\n"
            "- **RTX 3050 / 3050Ti / 4050**: Dư sức chiến eSports, AAA thiết lập vừa, dựng Premiere/After Effects cơ bản, AutoCAD 2D/3D nhẹ.\n"
            "- **RTX 4060 trở lên (8GB VRAM)**: Rất mạnh cho render 3D, Lumion/Enscape, Blender, AI local/Python CUDA, màn 2.5K game AAA.\n"
            "- **Máy trạm (Workstation — Quadro/RTX Ada)**: Độ ổn định dài hạn và chứng chỉ driver cho SolidWorks, Revit, cơ khí chuyên sâu.\n\n"
            "### 3. Màn hình, RAM/SSD & nâng cấp\n"
            "- Dân thiết kế/ảnh ưu tiên độ phủ màu cao (`100% sRGB`, 2.5K/3K); dân game cần `120Hz–240Hz`; dân code/văn phòng rất chuộng tỷ lệ `16:10` hiển thị nhiều dòng.\n"
            "- Luôn kiểm tra dữ liệu thực tế từ `CatalogAdapter` (tuyệt đối không tự bịa số đo pin nếu `battery` là null — xem [[Kiem-tra-Pin-va-Ngoai-hinh]] và [[Kien-truc-Tu-duy-Sale-Sau]]).\n",
        ),
        (
            "nghe-thuat-tu-van-kho-va-hang-sap-ve",
            "Nghệ thuật Tư vấn Linh hoạt Kho Sẵn & Hàng Đang Về",
            "Kết hợp khéo léo máy sẵn kho CON_HANG và máy đang về SAP_VE để giữ chân khách, tạo quyền lựa chọn và giữ suất sớm.",
            "Tư duy Sâu",
            "## Tư duy Sale giỏi trước tình trạng kho đa dạng\n"
            "Khách nhắn hỏi không chỉ để mua ngay trong 1 phút — nhiều khách sẵn sàng chờ 1 vài ngày để lấy đúng chiếc máy ưng ý nhất. "
            "Vì vậy kho sẵn (`catalog_con_hang`) và kho hàng đang về (`catalog_sap_ve`) đều là vũ khí tư vấn giá trị:\n\n"
            "### 1. Khi có máy sẵn kho (`CON_HANG`) khớp đúng ý\n"
            "- Báo rõ cấu hình + giá niêm yết chuẩn xác, nêu điểm sáng phù hợp nhất với nhu cầu khách để khách thấy \"đúng gu\".\n\n"
            "### 2. Khi mã khách hỏi đang ở kho sắp về (`SAP_VE`)\n"
            "- **Tư vấn tự nhiên như bình thường**: Trình bày đầy đủ thông số + mức giá dự kiến từ `catalog_sap_ve`, nói minh bạch đây là lô hàng **đang về**, hỏi khách có gấp không — nếu ưng có thể giữ suất ưu tiên báo ngay khi máy cập bến & test xong.\n"
            "- Đồng thời có thể gợi ý thêm 1 lựa chọn tương đương đang sẵn (`CON_HANG`) để khách so sánh giữa việc lấy ngay và chờ lô về.\n\n"
            "### 3. Khi cả kho sẵn và hàng đang về đều chưa có đúng mã khách nêu\n"
            "- Không trả lời cụt lủn kiểu robot. Vẫn trò chuyện niềm nở: xác nhận rõ tình trạng, gợi ý phương án gần nhất cùng tầm hiệu năng hoặc chủ động ghi nhận nhu cầu/ngân sách để kiểm tra nguồn nhập & thu cũ đổi mới phù hợp ([[Kien-truc-Tu-duy-Sale-Sau]]).\n",
        ),
        (
            "hoa-giai-ban-khoan-va-tai-chinh",
            "Hóa giải Băn khoăn Giá, Máy Likenew & Giải pháp Tài chính",
            "Giải tỏa nỗi lo máy qua sử dụng, pin, bảo hành và bắc cầu chênh lệch ngân sách bằng giá trị thực, trả góp hoặc thu cũ.",
            "Tư duy Sâu",
            "## Tâm lý phía sau câu nói \"hơi cao\" / \"bằng giá chỗ khác\"\n"
            "Không hạ thấp bất kỳ bên bán nào khác. Thay vào đó, giúp khách nhìn thấy **chi phí an tâm trọn vòng đời sử dụng**:\n\n"
            "### 1. Khi mã khách thích cao hơn ngân sách dự kiến\n"
            "- Không bác bỏ sở thích của khách và cũng không ép mua cố.\n"
            "- Trình bày thẳng thắn khoảng chênh nhẹ đó đổi lại được nâng cấp giá trị gì (chip đời mới hơn, card RTX mạnh hơn, màn đẹp hơn), đồng thời mở 2 cửa thoát tâm lý nhẹ nhàng:\n"
            "  1) **Trả góp nhẹ hàng tháng** qua thẻ tín dụng/hồ sơ linh hoạt để không dồn tiền mặt một lúc.\n"
            "  2) **Thu cũ đổi mới** bù trừ nếu khách đang có máy cũ, hoặc đặt cạnh 1 lựa chọn nằm gọn trong tầm tiền để khách tự do so sánh.\n\n"
            "### 2. Xóa bỏ nỗi lo máy qua sử dụng / mua từ xa\n"
            "- Nhấn mạnh quy trình kiểm định kỹ thuật 12 bước trước khi xuất kho, chính sách bảo hành & 1 đổi 1 minh bạch trong [[Chinh-sach-Bao-hanh-CitiLap]].\n"
            "- Với khách ở xa, đề xuất quay video thực tế máy đang chạy + Ship COD mở hộp bật nguồn kiểm tra đúng cấu hình mới thanh toán theo [[Quy-trinh-Ship-COD-Dong-kiem]] và [[Xu-ly-Phan-doi-Gia]].\n",
        ),
        (
            "tu-quan-tri-ngu-canh-va-nhip-chot",
            "Tự Quản trị Ngữ cảnh Dài hạn & Nhịp Chốt Tự nhiên",
            "Tự tổng hợp trí nhớ hội thoại xuyên suốt nhiều phiên chat, tránh hỏi lặp và dẫn dắt bước tiếp theo tự nhiên không ép buộc.",
            "Tư duy Sâu",
            "## Nguyên tắc trí nhớ sống (Living Conversation Memory)\n"
            "Mỗi lần khách quay lại nhắn tiếp — dù cách vài phút hay vài ngày — AI phải đọc lại ngữ cảnh mình tự tổng hợp trước đó để tiếp mạch ngay lập tức:\n"
            "- **Tuyệt đối không hỏi lại điều khách đã nói**: Nếu khách đã nêu mục đích dùng, tầm tiền, tỉnh thành, hay mã thích/không thích từ trước, hãy nối tiếp tự nhiên dựa trên nền tảng đó.\n"
            "- **Tự cập nhật `updated_customer_context` cô đọng, giàu tín hiệu**: Ghi rõ khách là ai/xưng hô, nhu cầu lõi, ngân sách & độ linh hoạt, các mã đã đề cập (kèm phản ứng thích/chê/chưa ưng của khách), vướng mắc tâm lý còn lại, và hướng mở cho lượt tiếp theo.\n\n"
            "## Nghệ thuật giữ nhịp chốt tự nhiên (Không rập khuôn)\n"
            "- Không phải tin nhắn nào cũng phải đọc lại địa chỉ showroom hay ép chốt đơn. Khi khách đang hỏi sâu kỹ thuật hoặc tâm sự băn khoăn, ưu tiên giải đáp thật \"đã\" và chân thành.\n"
            "- Khi cảm nhận khách đã rõ nhu cầu và có độ tin cậy cao, mới khéo léo mời một bước đi nhỏ ít áp lực (VD: gửi ảnh/video test thực tế, hẹn ghé showroom trải nghiệm trực tiếp, hoặc lên đơn COD đồng kiểm theo [[Kich-ban-Chot-don-Messenger]] & [[Kien-truc-Tu-duy-Sale-Sau]]).\n",
        ),
    ]
    wiki_page = (
        "Kien-truc-Tu-duy-Sale-Sau",
        "Kiến trúc Tư duy Sale Sâu & Tự chủ Ngữ cảnh CitiLap",
        "## Bản chất của tư vấn tự chủ\n"
        "AI của CitiLap không vận hành như máy trả lời tự động cứng nhắc mà là một chuyên viên tư vấn laptop có chiều sâu:\n"
        "1. Đọc vị cảm xúc, ẩn ý và mức độ sẵn sàng của từng khách hàng qua chuỗi hội thoại liên tục.\n"
        "2. Kết hợp linh hoạt cả kho máy sẵn (`CON_HANG`), máy đang về (`SAP_VE`), kiểm định pin/ngoại hình thực tế ([[Kiem-tra-Pin-va-Ngoai-hinh]]), "
        "chính sách bảo hành ([[Chinh-sach-Bao-hanh-CitiLap]]) và Ship COD đồng kiểm ([[Quy-trinh-Ship-COD-Dong-kiem]]).\n"
        "3. Hóa giải nhẹ nhàng băn khoăn tài chính ([[Xu-ly-Phan-doi-Gia]]) và mở bước tiếp theo tự nhiên ([[Kich-ban-Chot-don-Messenger]]).\n"
        "4. Tự duy trì trí nhớ sống về cuộc trò chuyện sau mỗi lượt để lần sau hiểu ngữ cảnh ngay lập tức mà không bao giờ hỏi lặp.\n",
    )
    return skills, wiki_page


def _ensure_deep_sales_brain_seeded(brain_root: Path, today: str) -> None:
    """
    Idempotently seed/refresh CitiLap deep cognitive skills & Wiki page in the default brain
    without overwriting owner edits (`origin != citilap-seed` or `learn_lock: true`).
    """
    skills, (wiki_slug, wiki_title, wiki_body) = _deep_cognitive_skills_and_wiki(today)
    skills_dir = brain_root / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    changed = False

    for slug, name, desc, grp, body in skills:
        skill_dir = skills_dir / slug
        disabled_dir = skills_dir / ".disabled" / slug
        if disabled_dir.is_dir():
            continue  # respect operator intentionally disabling this skill
        fp = skill_dir / "SKILL.md"
        should_write = False
        if not fp.exists():
            should_write = True
        else:
            try:
                existing_meta, _ = parse_frontmatter(fp.read_text(encoding="utf-8", errors="replace"))
                if (
                    str(existing_meta.get("origin") or "").strip() == "citilap-seed"
                    and not is_learn_locked(existing_meta)
                ):
                    should_write = True
            except OSError:
                should_write = False
        if should_write:
            skill_dir.mkdir(parents=True, exist_ok=True)
            fm = (
                f'---\nname: "{name}"\ndescription: "{desc}"\ngroup: "{grp}"\n'
                f"origin: citilap-seed\nstatus: active\ncreated: {today}\n---\n\n"
            )
            desired = fm + body
            try:
                cur_txt = fp.read_text(encoding="utf-8", errors="replace") if fp.exists() else ""
            except OSError:
                cur_txt = ""
            if cur_txt != desired:
                atomic_write_text(fp, desired)
                changed = True

    wiki_fp = brain_root / "wiki" / f"{wiki_slug}.md"
    if not wiki_fp.exists():
        fm_w = (
            f"---\ntype: wiki\nstatus: active\ntags: [wiki, citilap, deep-thinking]\norigin: citilap-seed\n"
            f"created: {today}\nupdated: {today}\n---\n# {wiki_title}\n\n"
        )
        atomic_write_text(wiki_fp, fm_w + wiki_body)
        changed = True

    wiki_idx_fp = brain_root / "wiki" / "index.md"
    if wiki_idx_fp.is_file():
        try:
            idx_txt = wiki_idx_fp.read_text(encoding="utf-8", errors="replace")
            if f"[[{wiki_slug}]]" not in idx_txt:
                idx_txt = idx_txt.rstrip() + f"\n- [[{wiki_slug}]] - Khung tư duy sâu: đọc vị tâm lý, phần cứng, kho hàng & tự quản trị ngữ cảnh\n"
                atomic_write_text(wiki_idx_fp, idx_txt)
                changed = True
        except OSError:
            pass

    if changed:
        invalidate_vault_cache(brain_root)
        invalidate_graph_cache(brain_root)


def _seed_citilap_default_knowledge(brain_root: Path, today: str) -> None:
    """Seed canonical CitiLap brand facts, interlinked Wiki playbooks, and Sales Skills (zero hardcoded prices)."""
    hn = CITILAP_BRAND["locations"][0]
    bn = CITILAP_BRAND["locations"][1]
    warranty = CITILAP_BRAND["warranty"]
    shipping = CITILAP_BRAND["shipping"]

    seed_facts: list[tuple[str, str, str, str]] = [
        (
            "citilap-showrooms",
            "Hệ thống Showroom & Hotline CitiLap",
            "business",
            f"- Trụ sở Hà Nội: {hn['address']} (Hotline: {hn['phone']}). {hn['freeship_note']}.\n"
            f"- Chi nhánh Bắc Ninh: {bn['address']} (Hotline: {bn['phone']}).\n"
            f"- Giờ làm việc: {CITILAP_BRAND['support_hours']}.\n"
            f"- Website chính thức: {CITILAP_BRAND['website']}.\n"
            f"- Liên kết: [[Chinh-sach-Bao-hanh-CitiLap]], [[Quy-trinh-Ship-COD-Dong-kiem]].",
        ),
        (
            "citilap-warranty-policy",
            "Chính sách Bảo hành & 1 đổi 1 CitiLap",
            "business",
            f"- Laptop mới: {warranty['new_laptop']}.\n"
            f"- Laptop likenew/đã qua sử dụng: {warranty['used_laptop']}.\n"
            f"- Chính sách đổi trả: {warranty['return_note']}.\n"
            f"- Ưu đãi showroom: {shipping['showroom_perks']}.\n"
            f"- Liên kết: [[Chinh-sach-Bao-hanh-CitiLap]], [[Xu-ly-Phan-doi-Gia]].",
        ),
        (
            "citilap-truth-guardrail",
            "Nguyên tắc Truth Guardrail về Giá & Cấu hình",
            "decision",
            "- TUYỆT ĐỐI không lưu giá laptop cố định vào Wiki hay Memory để tránh báo giá lỗi thời.\n"
            "- Mọi giá bán, cấu hình chi tiết, tình trạng CON_HANG và thời lượng pin phải lấy trực tiếp từ CatalogAdapter.\n"
            "- Mọi bảng trả góp tính bằng module định lượng `/installment`, không để LLM tự nhẩm.\n"
            "- Liên kết: [[Kich-ban-Tu-van-Sinh-vien]], [[Xu-ly-Phan-doi-Gia]].",
        ),
        (
            "citilap-cod-shipping",
            "Chính sách Ship COD & Đồng kiểm Toàn quốc",
            "business",
            f"- Đồng kiểm: {shipping['cod_inspection']}.\n"
            f"- Freeship Hà Nội: {shipping['hanoi_freeship']}.\n"
            f"- Liên kết: [[Quy-trinh-Ship-COD-Dong-kiem]], [[Chinh-sach-Bao-hanh-CitiLap]].",
        ),
    ]

    mem_lines = [
        "# MEMORY.md — Chỉ mục Bộ nhớ Dài hạn CitiLap",
        "",
        "Nạp tự động vào ngữ cảnh AI Giám đốc & Trợ lý bán hàng. Chi tiết nằm trong `memory/facts/`.",
        "",
    ]
    for slug, title, kind, body in seed_facts:
        fp = brain_root / "memory" / "facts" / f"{slug}.md"
        fm = (
            f"---\ntype: {kind}\nprovenance: owner_seed\norigin: citilap-seed\n"
            f"created: {today}\nupdated: {today}\n---\n# {title}\n\n"
        )
        atomic_write_text(fp, fm + body + "\n")
        hook = body.splitlines()[0].lstrip("- ").strip()[:100]
        mem_lines.append(f"- [{title}](facts/{slug}.md) - {hook}")
    atomic_write_text(brain_root / "memory" / "MEMORY.md", "\n".join(mem_lines) + "\n")

    seed_wiki: list[tuple[str, str, str]] = [
        (
            "Chinh-sach-Bao-hanh-CitiLap",
            "Tóm tắt chuẩn bảo hành 1 đổi 1 và kiểm định 12 bước",
            "## Bảo hành tiêu chuẩn\n"
            f"- Laptop mới: {warranty['new_laptop']}.\n"
            f"- Laptop qua sử dụng: {warranty['used_laptop']}.\n"
            f"- {warranty['return_note']}.\n\n"
            "## Cách dùng khi tư vấn\n"
            "- Nhấn mạnh kiểm định kỹ thuật 12 bước khi khách băn khoăn máy cũ, xem thêm [[Xu-ly-Phan-doi-Gia]] và [[Kiem-tra-Pin-va-Ngoai-hinh]].\n"
            "- Kết hợp với [[Quy-trinh-Ship-COD-Dong-kiem]] cho khách ở tỉnh.\n",
        ),
        (
            "Quy-trinh-Ship-COD-Dong-kiem",
            "Chốt đơn khách ở tỉnh bằng đồng kiểm mở hộp",
            "## Lợi thế niềm tin CitiLap\n"
            f"- {shipping['cod_inspection']}.\n"
            f"- {shipping['hanoi_freeship']}.\n\n"
            "## Quy trình 3 bước\n"
            "1. Gửi ảnh Spec-Card chuẩn từ hệ thống cùng video quay thực tế máy.\n"
            "2. Nhắc rõ quyền mở hộp bật nguồn kiểm tra đúng cấu hình trước khi thanh toán.\n"
            "3. Đối chiếu bảo hành theo [[Chinh-sach-Bao-hanh-CitiLap]] và chốt qua [[Kich-ban-Chot-don-Messenger]].\n",
        ),
        (
            "Xu-ly-Phan-doi-Gia",
            "Khung xử lý khi khách chê giá cao hoặc so sánh nơi khác",
            "## Nguyên tắc vàng\n"
            "- Không hạ thấp đối thủ, không tự ý bịa giá giảm ngoài Catalog.\n"
            "- Chuyển trọng tâm sang giá trị trọn gói: kiểm định 12 bước, [[Chinh-sach-Bao-hanh-CitiLap]], "
            "miễn phí cài đặt & nâng cấp công lắp, và [[Quy-trinh-Ship-COD-Dong-kiem]].\n\n"
            "## Gợi ý giải pháp thay thế\n"
            "- Đề xuất phương án trả góp 0% (dùng Copilot `/installment`) hoặc thu cũ đổi mới (`/tradein`).\n"
            "- Xem thêm [[Kich-ban-Tu-van-Sinh-vien]] và [[Kich-ban-Chot-don-Messenger]].\n",
        ),
        (
            "Kich-ban-Tu-van-Sinh-vien",
            "Tư vấn laptop học tập, kế toán, lập trình, đồ họa cho sinh viên",
            "## Khai thác 3 thông tin cốt lõi\n"
            "1. Ngành học / phần mềm chính (Office, AutoCAD, code, Adobe, game).\n"
            "2. Ngân sách dự kiến và nhu cầu di chuyển (trọng lượng, pin).\n"
            "3. Khu vực nhận hàng (showroom Hà Nội / Bắc Ninh hay [[Quy-trinh-Ship-COD-Dong-kiem]]).\n\n"
            "## Gợi ý dòng máy\n"
            "- Văn phòng / lập trình bền bỉ: ThinkPad, Dell Latitude (pin tốt, bàn phím sướng).\n"
            "- Đồ họa / kỹ thuật: Precision, ZBook, Gaming RTX (luôn tra SKU `CON_HANG` trong Catalog).\n"
            "- Tham khảo [[Kiem-tra-Pin-va-Ngoai-hinh]] và [[Xu-ly-Phan-doi-Gia]].\n",
        ),
        (
            "Kiem-tra-Pin-va-Ngoai-hinh",
            "Cách trả lời trung thực về pin và ngoại hình máy likenew",
            "## Quy tắc trung thực\n"
            "- Chỉ báo số giờ pin khi Catalog có trường `battery_test` đã đo thực tế.\n"
            "- Nếu chưa có `battery_test`, hẹn khách kỹ thuật test trực tiếp và quay video gửi Zalo/Messenger.\n"
            "- Luôn gắn kèm [[Chinh-sach-Bao-hanh-CitiLap]] để khách yên tâm.\n",
        ),
        (
            "Kich-ban-Chot-don-Messenger",
            "Quy trình chốt lịch qua showroom hoặc lên đơn COD",
            "## 3 tín hiệu khách sẵn sàng chốt\n"
            "- Hỏi địa chỉ showroom, hỏi phí ship tỉnh, hoặc hỏi phương thức trả góp.\n\n"
            "## Hành động kế tiếp\n"
            "- Mời ghé showroom Hà Nội (23/40 Tạ Quang Bửu) hoặc Bắc Ninh (40 Trần Hưng Đạo) giữ máy.\n"
            "- Với khách xa, chốt theo [[Quy-trinh-Ship-COD-Dong-kiem]] và gắn mã theo dõi nguồn Group.\n",
        ),
    ]

    wiki_idx_lines = [
        "# Wiki Index — Bản đồ Tri thức Bán hàng CitiLap",
        "",
        "## Chính sách & Kịch bản Cốt lõi",
    ]
    for title, hook, body in seed_wiki:
        fp = brain_root / "wiki" / f"{title}.md"
        fm = (
            f"---\ntype: wiki\nstatus: active\ntags: [wiki, citilap]\norigin: citilap-seed\n"
            f"created: {today}\nupdated: {today}\n---\n# {title.replace('-', ' ')}\n\n"
        )
        atomic_write_text(fp, fm + body)
        wiki_idx_lines.append(f"- [[{title}]] - {hook}")
    atomic_write_text(brain_root / "wiki" / "index.md", "\n".join(wiki_idx_lines) + "\n")

    seed_skills: list[tuple[str, str, str, str, str]] = [
        (
            "tu-van-sinh-vien",
            "Tư vấn Laptop Sinh viên",
            "Khai thác ngành học, ngân sách và đề xuất 2-3 mã laptop CON_HANG phù hợp từ Catalog.",
            "Tư vấn",
            "## Khi nào dùng\nKhách là sinh viên hoặc phụ huynh hỏi mua laptop học tập, kế toán, IT, kỹ thuật.\n\n"
            "## Quy trình\n1. Hỏi nhanh ngành học + phần mềm cần chạy + tầm ngân sách.\n"
            "2. Tra đúng SKU `CON_HANG` trong CatalogAdapter (không tự bịa giá).\n"
            "3. Đề xuất 2 lựa chọn (tối ưu ngân sách vs tối ưu cấu hình) và gửi Spec-Card.\n"
            "4. Tham chiếu [[Kich-ban-Tu-van-Sinh-vien]] và [[Chinh-sach-Bao-hanh-CitiLap]].\n",
        ),
        (
            "xu-ly-phan-doi-gia",
            "Xử lý Phản đối Giá",
            "Chuyển hóa băn khoăn về giá sang giá trị kiểm định 12 bước, bảo hành 1 đổi 1 và trả góp 0%.",
            "Chốt đơn",
            "## Khi nào dùng\nKhách nói giá cao, chát, hoặc so sánh với nơi bán rẻ hơn.\n\n"
            "## Quy trình\n1. Đồng cảm nhu cầu tiết kiệm của khách, không chê đối thủ.\n"
            "2. Nêu rõ bảo hành [[Chinh-sach-Bao-hanh-CitiLap]] và miễn phí cài đặt/nâng cấp.\n"
            "3. Gợi ý dự toán trả góp (`/installment`) hoặc thu cũ đổi mới (`/tradein`).\n"
            "4. Tham chiếu [[Xu-ly-Phan-doi-Gia]].\n",
        ),
        (
            "chot-don-cod",
            "Chốt đơn Ship COD Toàn quốc",
            "Xây dựng niềm tin với khách ở tỉnh bằng chính sách mở hộp đồng kiểm bật nguồn trước thanh toán.",
            "Chốt đơn",
            "## Khi nào dùng\nKhách ở tỉnh xa muốn mua máy nhưng lo ngại hàng không đúng mô tả.\n\n"
            "## Quy trình\n1. Cam kết mở hộp đồng kiểm đúng mã máy, cấu hình, bật nguồn theo [[Quy-trinh-Ship-COD-Dong-kiem]].\n"
            "2. Gửi Spec-Card + đề nghị quay video thực tế máy trước khi đóng gói.\n"
            "3. Xác nhận thông tin giao nhận và bảo hành [[Chinh-sach-Bao-hanh-CitiLap]].\n",
        ),
        (
            "tu-van-do-hoa-gaming",
            "Tư vấn Đồ họa, Kỹ thuật & Gaming",
            "Chọn laptop có GPU rời, tản nhiệt khỏe cho AutoCAD, Revit, Premiere, 3D và game từ kho CON_HANG.",
            "Tư vấn",
            "## Khi nào dùng\nKhách hỏi máy làm đồ họa, dựng phim, vẽ kỹ thuật CAD/Revit, kiến trúc hoặc chơi game.\n\n"
            "## Quy trình\n1. Xác nhận phần mềm/tựa game chính và ngân sách.\n"
            "2. Ưu tiên mã có card rời RTX/Quadro, RAM >= 16GB sẵn hàng `CON_HANG` trong Catalog.\n"
            "3. Báo trung thực tình trạng pin theo [[Kiem-tra-Pin-va-Ngoai-hinh]] và mời test hiệu năng thực tế.\n",
        ),
        (
            "chot-lich-showroom-tra-gop",
            "Chốt lịch Showroom & Trả góp / Thu cũ",
            "Mời khách ghé showroom Hà Nội/Bắc Ninh trải nghiệm máy thật hoặc hỗ trợ dự toán trả góp, thu cũ lên đời.",
            "Chốt đơn",
            "## Khi nào dùng\nKhách hỏi địa chỉ xem máy, hỏi trả góp thẻ tín dụng hoặc muốn đổi máy cũ lên đời.\n\n"
            "## Quy trình\n1. Cung cấp đúng địa chỉ showroom Hà Nội (23/40 Tạ Quang Bửu) hoặc Bắc Ninh (40 Trần Hưng Đạo) từ [[citilap-showrooms]].\n"
            "2. Dùng công cụ định lượng `/installment` cho trả góp và `/tradein` (định giá thủ công) cho thu cũ.\n"
            "3. Chốt khung giờ khách ghé theo [[Kich-ban-Chot-don-Messenger]].\n",
        ),
        (
            "sale-chot-nhanh-nhiet-tinh",
            "Phong cách Sale Nhiệt tình, Đơn giản & Chốt sớm",
            "Tư vấn ngắn gọn, dễ hiểu, nhiệt tình và luôn kết bằng câu hỏi chốt đơn nhẹ để khách dễ phản hồi.",
            "Kỹ năng Sale",
            "## Khi nào dùng\nÁp dụng cho MỌI cuộc trò chuyện tư vấn laptop trên Messenger, Fanpage, Zalo, Pancake.\n\n"
            "## Quy trình\n1. Mở đầu thân thiện nhiệt tình, báo thẳng 1–2 mã chuẩn nhất.\n"
            "2. Giải thích công dụng đơn giản, không lan man thông số khô.\n"
            "3. Kết thúc bằng 1 lời mời rõ ràng: gửi ảnh/video máy thật, ghé showroom hoặc Ship COD đồng kiểm.\n",
        ),
        (
            "tu-van-dung-ma-hoac-thay-the",
            "Báo Đúng Mã Khách Hỏi & Gợi Ý Đời Sát Nhất",
            "Khi khách hỏi tên/đời máy cụ thể (VD: Y7000 2024, Y7000 2025, ThinkPad T14), báo đúng mã đó trước.",
            "Tư vấn",
            "## Khi nào dùng\nKhách hỏi đích danh tên mã máy hoặc năm sản xuất.\n\n"
            "## Quy trình\n1. Đối chiếu đúng mã & năm trong Catalog CON_HANG.\n"
            "2. Nếu đời mới tạm hết (VD 2025), gợi ý ngay đời sát nhất cùng dòng (VD 2024).\n",
        ),
        (
            "tu-van-gaming-do-hoa",
            "Tư vấn Laptop Gaming & Đồ họa Kỹ thuật",
            "Chọn đúng máy Gaming/Đồ họa (Legion Y7000/R7000P/R9000P, ROG, Nitro) theo VGA RTX, màn 144Hz-165Hz và ngân sách.",
            "Tư vấn",
            "## Khi nào dùng\nKhách hỏi Legion Y7000, Y7000P, R7000P, ROG, Nitro hoặc máy làm đồ họa/game.\n\n"
            "## Quy trình\n1. Nhấn mạnh Card rời RTX + Chip HX/H + Màn 144Hz-240Hz.\n"
            "2. Chọn đúng mã CON_HANG theo phân khúc và mời test tản nhiệt/gửi video thực tế.\n",
        ),
        (
            "tu-van-ultrabook-van-phong",
            "Tư vấn Ultrabook & Laptop Văn phòng Mỏng nhẹ",
            "Tư vấn ThinkPad, Dell Latitude/Plus, Honor Magicbook, Huawei Matebook theo tiêu chí gọn nhẹ, màn đẹp, phím sướng.",
            "Tư vấn",
            "## Khi nào dùng\nKhách làm văn phòng, kế toán, kinh doanh, hay di chuyển tìm Ultrabook mỏng nhẹ.\n\n"
            "## Quy trình\n1. Nói ngắn gọn lợi ích thực tế (nhẹ tay, mượt nhiều tab, phím êm).\n"
            "2. Chọn 1–2 mẫu CON_HANG sát tầm tiền và hẹn xem máy showroom hoặc Ship COD đồng kiểm.\n",
        ),
        (
            "chot-hen-xem-may-va-coc",
            "Chốt hẹn Xem máy Showroom & Ship COD Giữ suất",
            "Chuyển khách đang lưỡng lự sang đặt hẹn qua showroom test máy, quay video cận cảnh hoặc lên đơn Ship COD đồng kiểm.",
            "Chốt đơn",
            "## Khi nào dùng\nKhi đã báo giá xong và khách hỏi thêm về máy, địa chỉ, trả góp hoặc ship tỉnh.\n\n"
            "## Quy trình\n1. Hẹn khách gần HN/BN ghé showroom (23/40 Tạ Quang Bửu / 40 Trần Hưng Đạo) giữ máy.\n"
            "2. Khách tỉnh nhấn mạnh Ship COD mở hộp bật nguồn đồng kiểm + 1 đổi 1 trong 7 ngày.\n",
        ),
    ]
    for slug, name, desc, grp, body in seed_skills:
        skill_dir = brain_root / "skills" / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        fm = (
            f'---\nname: "{name}"\ndescription: "{desc}"\ngroup: "{grp}"\n'
            f"origin: citilap-seed\nstatus: active\ncreated: {today}\n---\n\n"
        )
        atomic_write_text(skill_dir / "SKILL.md", fm + body)

    for slug, content in _persona_seed_entries(today):
        atomic_write_text(brain_root / "agents" / f"{slug}.md", content)
    _ensure_deep_sales_brain_seeded(brain_root, today)
    invalidate_vault_cache(brain_root)


# ==================== Javis Wiki Targeted Recall & Compact Map (Javis OS 0.692.0) ====================


def _strip_vi_accents(text: str) -> str:
    raw = (text or "").strip().lower().replace("đ", "d")
    decomposed = unicodedata.normalize("NFD", raw)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def query_wiki_sections(
    brain_root: Path,
    query: str,
    *,
    max_chars: int = 2400,
) -> dict[str, Any]:
    """
    Targeted Wiki/Sources section recall (adapted from Javis OS `javis_wiki`, 0.692.0):
    Searches accent-insensitively across `wiki/` and `sources/`, extracts only the matching
    `##` sections rather than dumping whole pages, and reports omitted sections if truncated.
    """
    q_norm = _strip_vi_accents(query)
    q_tokens = [tok for tok in re.findall(r"[a-z0-9]{2,}", q_norm)]
    if not q_tokens:
        return {"ok": True, "query": query, "matches": [], "text": "", "truncated": False, "omitted_sections": []}

    candidates: list[tuple[int, str, str, str]] = []
    for folder in ("wiki", "sources"):
        root_dir = brain_root / folder
        if not root_dir.is_dir():
            continue
        for fp in sorted(root_dir.rglob("*.md")):
            try:
                raw = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = fp.relative_to(brain_root).as_posix()
            _meta, body = parse_frontmatter(raw)
            sections = re.split(r"(?m)(?=^##\s+)", body.strip())
            for sec in sections:
                sec_clean = sec.strip()
                if not sec_clean:
                    continue
                first_line = sec_clean.splitlines()[0].lstrip("# ").strip()
                sec_norm = _strip_vi_accents(sec_clean + " " + rel)
                score = sum(2 if tok in _strip_vi_accents(first_line) else 1 for tok in q_tokens if tok in sec_norm)
                if score > 0:
                    candidates.append((score, rel, first_line[:80], sec_clean))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    used = 0
    kept: list[dict[str, Any]] = []
    omitted: list[str] = []
    chunks: list[str] = []
    limit = max(300, int(max_chars))

    for score, rel, heading, sec_text in candidates:
        block = f"### [{rel}] {heading}\n{sec_text[:900]}"
        if used + len(block) > limit and kept:
            omitted.append(f"{rel} :: {heading}")
            continue
        if len(block) > limit and not kept:
            block = block[:limit]
        kept.append({"rel_path": rel, "heading": heading, "score": score, "excerpt": sec_text[:900]})
        chunks.append(block)
        used += len(block) + 2

    return {
        "ok": True,
        "query": query,
        "matches": kept,
        "text": "\n\n".join(chunks),
        "truncated": bool(omitted),
        "omitted_sections": omitted[:20],
    }


def build_compact_wiki_map(brain_root: Path, *, max_chars: int = 1500) -> dict[str, Any]:
    """
    Compact Wiki health map (Javis OS 0.692.0): page count, most linked pages,
    orphan pages, and broken `[[wikilink]]` references in <= 1500 chars.
    """
    wiki_dir = brain_root / "wiki"
    all_pages: dict[str, Path] = {}
    if wiki_dir.is_dir():
        for fp in sorted(wiki_dir.rglob("*.md")):
            all_pages[fp.stem.lower()] = fp

    # Also include memory/skills/sources stems so valid cross-links aren't flagged broken
    known_targets: set[str] = set(all_pages.keys())
    for folder in ("memory", "skills", "sources"):
        fdir = brain_root / folder
        if fdir.is_dir():
            for fp in fdir.rglob("*.md"):
                known_targets.add(fp.stem.lower())
                if fp.name.lower() == "skill.md":
                    known_targets.add(fp.parent.name.lower())

    inbound: dict[str, int] = {k: 0 for k in all_pages}
    broken: list[str] = []
    wl_re = re.compile(r"\[\[([^\[\]|#]+)(?:#[^\[\]|]+)?(?:\|[^\[\]]+)?\]\]")

    for stem, fp in all_pages.items():
        try:
            txt = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in wl_re.finditer(txt):
            target = m.group(1).strip().lower()
            if not target:
                continue
            if target in inbound and target != stem:
                inbound[target] += 1
            elif target not in known_targets:
                broken.append(f"{fp.name} -> [[{m.group(1).strip()}]]")

    top_linked = sorted(
        [(k, cnt) for k, cnt in inbound.items() if cnt > 0],
        key=lambda x: (-x[1], x[0]),
    )[:5]
    orphans = sorted([k for k, cnt in inbound.items() if cnt == 0 and k != "index"])

    lines = [
        f"Tổng trang Wiki: {len(all_pages)}",
        "Trang được nối nhiều nhất: " + (", ".join(f"[[{k}]] ({c})" for k, c in top_linked) if top_linked else "chưa có"),
        f"Trang mồ côi ({len(orphans)}): " + (", ".join(f"[[{o}]]" for o in orphans[:6]) if orphans else "không có"),
        f"Link gãy ({len(broken)}): " + (", ".join(broken[:5]) if broken else "không có"),
    ]
    summary = "\n".join(lines)[: max(300, int(max_chars))]
    return {
        "ok": True,
        "page_count": len(all_pages),
        "top_linked": [{"slug": k, "count": c} for k, c in top_linked],
        "orphan_pages": orphans,
        "broken_links": broken,
        "summary": summary,
    }
