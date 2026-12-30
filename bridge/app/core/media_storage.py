"""Space checks and eviction for the Mini PC media library."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import re
import shutil
import threading

from app.config import settings

_THUMB = re.compile(r"thumb[1-9][0-9]*_[0-9a-f]{32}\.webp")
_write_lock = threading.Lock()


def publish_media(tmp: Path, dest: Path, data: bytes, *, thumbnail: bool = False) -> None:
    """Reserve free space before staging. Only generated thumbnails may be evicted."""
    with _write_lock:
        directory = dest.parent
        if directory.is_symlink() or directory.is_junction() or tmp.parent != directory:
            raise ValueError("Invalid storage directory")
        needed = len(data) + settings.media_min_free_bytes
        free = shutil.disk_usage(directory).free
        if thumbnail or free < needed:
            cache = directory if thumbnail else directory / "thumbs"
            budget = settings.media_thumb_budget_bytes
            if thumbnail and (len(data) > budget or not _THUMB.fullmatch(dest.name)):
                raise OSError(errno.ENOSPC, "Thumbnail budget exceeded")
            if not cache.is_dir() or cache.is_symlink() or cache.is_junction():
                raise OSError(errno.ENOSPC, "No reclaimable cache")
            entries = []
            total = 0
            for path in cache.iterdir():
                if path == dest or not _THUMB.fullmatch(path.name) or path.is_symlink():
                    continue
                try:
                    if not path.is_file():
                        continue
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                entries.append((stat.st_mtime_ns, path, stat.st_size))
                total += stat.st_size
            if free + total < needed:
                raise OSError(errno.ENOSPC, "Media storage reserve reached")
            for _, path, size in sorted(entries):
                if (not thumbnail or total + len(data) <= budget) and free >= needed:
                    break
                try:
                    path.unlink()
                except OSError:
                    continue
                total -= size
                if free < needed:
                    free = shutil.disk_usage(directory).free
            if thumbnail and total + len(data) > budget:
                raise OSError(errno.ENOSPC, "Thumbnail budget exceeded")
        if free < needed:
            raise OSError(errno.ENOSPC, "Media storage reserve reached")
        with tmp.open("xb") as stream:
            stream.write(data)
        os.replace(tmp, dest)
