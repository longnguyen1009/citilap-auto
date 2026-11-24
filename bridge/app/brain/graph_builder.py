"""
Knowledge Graph builder for Second Brain (adapted from Javis OS server/graph_builder.py, MIT License).

Scans markdown notes, strips code fences / inline code before extracting `[[wikilink]]` edges,
caches per-file parse metadata by (mtime_ns, size), and returns nodes, edges, categories,
stats, and a deterministic ETag.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Match [[Note]] and [[folder/Note|alias]] or [[Note#section]]
WIKILINK_RE = re.compile(r"\[\[([^\]\|#]+)(?:[#\|][^\]]*)?\]\]")
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")

FOLDER_COLORS: dict[str, str] = {
    "memory": "#8b93ff",
    "wiki": "#3fdc9a",
    "sources": "#f0a24a",
    "skills": "#ff7a9c",
    "agents": "#4aa8ff",
    "javis": "#b98cff",
}

_CACHE_VER = 1
_locks_lock = threading.Lock()
_root_locks: dict[str, threading.Lock] = {}
_file_cache: dict[str, dict[str, tuple[int, int, int, list[str]]]] = {}
_result_cache: dict[tuple[tuple[str, ...], bool, int], tuple[str, dict[str, Any]]] = {}
_RESULT_MAX = 16


def strip_code_blocks(text: str) -> str:
    """Remove fenced and inline code so bash `[[ ... ]]` never becomes a fake wikilink."""
    cleaned = _CODE_FENCE_RE.sub(" ", text or "")
    return _INLINE_CODE_RE.sub(" ", cleaned)


def extract_wikilinks(text: str) -> Iterator[str]:
    """Yield normalized lowercase target note stems from markdown `[[wikilink]]` syntax."""
    for match in WIKILINK_RE.finditer(strip_code_blocks(text)):
        target = match.group(1).strip().split("/")[-1].strip().lower()
        if target:
            yield target


def _color_for(rel_path: str) -> str:
    top = rel_path.split("/")[0].lower()
    for key, color in FOLDER_COLORS.items():
        if top.startswith(key):
            return color
    return "#9d7aff"


def _top_folder(rel_path: str) -> str:
    parts = rel_path.split("/")
    return parts[0] if len(parts) > 1 else "root"


def _root_lock(root: str) -> threading.Lock:
    with _locks_lock:
        lk = _root_locks.get(root)
        if lk is None:
            lk = _root_locks[root] = threading.Lock()
        return lk


def _scan_root(root: str) -> list[tuple[str, str, os.stat_result]]:
    out: list[tuple[str, str, os.stat_result]] = []
    seen: set[str] = set()
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        cur_dir = os.path.join(root, rel_dir) if rel_dir else root
        try:
            real = os.path.realpath(cur_dir)
            if real in seen:
                continue
            seen.add(real)
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subdirs: list[str] = []
        for entry in entries:
            if entry.name.startswith("."):
                continue
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            try:
                if entry.is_dir():
                    subdirs.append(rel)
                elif entry.name.endswith(".md") and entry.is_file():
                    out.append((rel, entry.path, entry.stat()))
            except OSError:
                continue
        stack.extend(reversed(subdirs))
    return out


def _parse_file(fpath: str, st: os.stat_result) -> tuple[int, int, int, list[str]]:
    born = min(getattr(st, "st_birthtime", st.st_ctime), st.st_mtime)
    try:
        with open(fpath, encoding="utf-8", errors="replace") as fh:
            targets = list(dict.fromkeys(extract_wikilinks(fh.read())))
    except OSError:
        targets = []
    return (st.st_mtime_ns, st.st_size, int(born), targets)


def _collect(root: str, budget: int) -> list[tuple[str, str, int, int, int, list[str]]]:
    with _root_lock(root):
        old = _file_cache.get(root, {})
        scanned = _scan_root(root)
        fresh: dict[str, tuple[int, int, int, list[str]]] = {}
        out: list[tuple[str, str, int, int, int, list[str]]] = []
        for rel, fpath, st in scanned:
            if len(out) >= budget:
                break
            ent = old.get(rel)
            if not (ent is not None and ent[0] == st.st_mtime_ns and ent[1] == st.st_size):
                ent = _parse_file(fpath, st)
            fresh[rel] = ent
            out.append((rel, fpath, ent[0], ent[1], ent[2], ent[3]))
        _file_cache[root] = fresh
        return out


def invalidate_graph_cache(root: str | Path | None = None) -> None:
    """Clear in-memory graph caches after vault mutations."""
    if root is None:
        _file_cache.clear()
        _result_cache.clear()
        return
    r = str(root)
    _file_cache.pop(r, None)
    for key in list(_result_cache.keys()):
        if r in key[0]:
            _result_cache.pop(key, None)


def graph_with_etag(
    roots: list[str],
    *,
    max_files: int = 2000,
    include_orphans: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Build knowledge graph and return `(etag, payload)` with incremental caching."""
    per_root: list[tuple[str, list[tuple[str, str, int, int, int, list[str]]]]] = []
    left = max_files
    for root in roots:
        if not root or not os.path.isdir(root) or left <= 0:
            continue
        files = _collect(root, left)
        left -= len(files)
        per_root.append((root, files))

    h = hashlib.sha1(f"{_CACHE_VER}|{max_files}|{int(include_orphans)}".encode("utf-8"))
    for root, files in per_root:
        h.update(b"\0R" + root.encode("utf-8", "surrogatepass"))
        for rel, _fp, mt, size, _b, _t in files:
            h.update(f"\0{rel}\1{mt}\1{size}".encode("utf-8", "surrogatepass"))
    etag = h.hexdigest()[:24]

    cache_key = (tuple(roots), bool(include_orphans), max_files)
    hit = _result_cache.get(cache_key)
    if hit and hit[0] == etag:
        return hit

    data = _build_from(per_root, include_orphans=include_orphans)
    if len(_result_cache) >= _RESULT_MAX:
        _result_cache.pop(next(iter(_result_cache)))
    _result_cache[cache_key] = (etag, data)
    return etag, data


def build_graph(
    roots: list[str],
    *,
    max_files: int = 2000,
    include_orphans: bool = True,
) -> dict[str, Any]:
    """Build knowledge graph `{nodes, edges, categories, stats}` for the given markdown roots."""
    return graph_with_etag(roots, max_files=max_files, include_orphans=include_orphans)[1]


def _build_from(
    per_root: list[tuple[str, list[tuple[str, str, int, int, int, list[str]]]]],
    *,
    include_orphans: bool,
) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []
    all_files: list[tuple[str, list[str]]] = []

    for _root, files in per_root:
        for rel, _fp, _mt, _size, born, targets in files:
            stem = rel.rsplit("/", 1)[-1][:-3]
            # Disambiguate generic index/SKILL filenames by parent folder so every skill/index gets its own node
            if stem.lower() in ("skill", "index", "readme") and "/" in rel:
                parent_name = rel.rsplit("/", 2)[-2]
                label = f"{parent_name}/{stem}" if stem.lower() != "skill" else parent_name
                node_id = f"{parent_name}/{stem}".lower()
            else:
                label = stem
                node_id = stem.lower()
            if node_id in nodes:
                continue
            nodes[node_id] = {
                "id": node_id,
                "label": label,
                "folder": _top_folder(rel),
                "color": _color_for(rel),
                "path": rel,
                "links": 0,
                "t": born,
            }
            all_files.append((node_id, targets))

    # Map bare stems as alias lookup for wikilink resolution
    stem_to_id: dict[str, str] = {}
    for nid, nd in nodes.items():
        bare = str(nd["path"]).rsplit("/", 1)[-1][:-3].lower()
        stem_to_id.setdefault(bare, nid)
        stem_to_id.setdefault(nid, nid)

    for node_id, targets in all_files:
        for target_stem in targets:
            resolved = stem_to_id.get(target_stem)
            if resolved and resolved != node_id:
                edges.append({"source": node_id, "target": resolved})
                nodes[node_id]["links"] = int(nodes[node_id]["links"]) + 1
                nodes[resolved]["links"] = int(nodes[resolved]["links"]) + 1

    seen_pairs: set[tuple[str, str]] = set()
    unique_edges: list[dict[str, str]] = []
    for edge in edges:
        a, b = edge["source"], edge["target"]
        pair = (a, b) if a < b else (b, a)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            unique_edges.append(edge)

    orphan_count = sum(1 for n in nodes.values() if int(n["links"]) == 0)
    if include_orphans:
        keep = set(nodes.keys())
    else:
        keep = {nid for nid, n in nodes.items() if int(n["links"]) > 0} or set(nodes.keys())

    node_list = [n for nid, n in nodes.items() if nid in keep]
    edge_list = [e for e in unique_edges if e["source"] in keep and e["target"] in keep]

    cat_counter: Counter[str] = Counter()
    for n in node_list:
        segs = str(n["path"]).split("/")
        cat = segs[-2] if len(segs) >= 2 else "root"
        cat = re.sub(r"^\d+\s*[-_.]\s*", "", cat).strip()
        if cat:
            cat_counter[cat] += 1
    categories = [{"name": c, "count": cnt} for c, cnt in cat_counter.most_common(8)]

    return {
        "nodes": node_list,
        "edges": edge_list,
        "categories": categories,
        "stats": {
            "total_notes": len(node_list),
            "total_links": len(edge_list),
            "orphans": orphan_count,
            "hidden": len(nodes) - len(node_list),
        },
    }
