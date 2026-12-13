"""Read post thumbnails and, when a collage hides photos, follow the scoped viewer."""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from app.hunting.vision import clean_image


def capture(
    page: Any,
    pid: str,
    card: dict[str, Any],
    allowed: Callable[[], bool],
    until: float,
    remaining: int,
    cached: set[int],
) -> list[tuple[int, bytes]]:
    ids = [str(x) for x in card.get("photos", []) if re.fullmatch(r"\d{6,25}", str(x))]
    if not ids or not re.fullmatch(r"\d{6,25}", pid) or not hasattr(page, "locator"):
        return []
    limit = min(12, card["photo_total"])
    result: list[tuple[int, bytes]] = []

    def ready() -> bool:
        return time.monotonic() < until and allowed()

    def snap(index: int, img: Any) -> None:
        if img.evaluate("i=>i.complete && i.naturalWidth>=60 && i.naturalHeight>=60", timeout=400):
            result.append((index, clean_image(img.screenshot(type="png", timeout=650))))

    def thumb(fid: str) -> Any:
        return page.locator(f'img[data-hunt-photo="{pid}-{fid}"]').first

    if (
        limit
        and remaining
        and card["photo_total"] > len(ids)
        and ready()
        and not page.locator('[role="dialog"]:visible').count()
    ):
        # Open only the marked photo. Do not click unrelated top-level controls.
        old_url = page.url
        dialog = page.locator('[role="dialog"]:visible').filter(has=page.locator("img")).first
        opened = False
        try:
            thumb(ids[0]).click(timeout=600)
            dialog.wait_for(state="visible", timeout=750)
            opened = True
            seen: set[str] = set()
            for index in range(limit):
                if not ready():
                    break
                images = dialog.locator("img:visible")
                chosen = images.evaluate_all("""els=>els.map((e,i)=>[i,e.width*e.height,e.currentSrc])
                    .filter(row=>row[1]>30000).sort((a,b)=>b[1]-a[1])[0]""")
                if not chosen or not chosen[2] or chosen[2] in seen:
                    break
                seen.add(chosen[2])
                if index not in cached:
                    snap(index, images.nth(chosen[0]))
                if len(result) >= remaining:
                    break
                nxt = dialog.get_by_role(
                    "button", name=re.compile(r"^(Next(?: photo)?|Tiếp|Ảnh tiếp theo)$", re.I)
                )
                if index + 1 >= limit or nxt.count() != 1 or not ready():
                    break
                nxt.click(timeout=500)
                page.wait_for_timeout(230)
        except Exception:
            pass
        finally:
            if opened and allowed() and dialog.count():
                page.keyboard.press("Escape")
                page.wait_for_timeout(120)
        if page.url != old_url or page.locator('[role="dialog"]:visible').count():
            raise RuntimeError("PHOTO_VIEWER_NOT_RESTORED")
    done = {i for i, _ in result}
    for i, fid in enumerate(ids[:limit]):
        if i in done or i in cached or len(result) >= remaining or not ready():
            continue
        try:
            snap(i, thumb(fid))
        except Exception:
            continue
    return result
