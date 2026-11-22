"""
Multi-Sale Concurrent Post Coverage (Swarm Fan-Out).

Enables multiple Sale accounts to comment concurrently on the SAME high-value Facebook Group post,
each with:
- Distinct persona-tailored wording (`sale_1`..`sale_5` templates + varied SKU angle)
- Unique Spec-Card PNG image (different persona accent color + unique SHA-256 hash)
- Staggered execution delay (`multi_sale_stagger_seconds`)
- Strict per-account idempotency (`comment:{fb_post_id}:{account_id}`) so no single Sale ever double-comments
- Full Truth Guardrail & `CatalogAdapter` price/availability verification
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator
from app.autosale.spec_card import generate_spec_card_png
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output
from app.core.engine import normalize_stable_author_id
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    DiscoveredPost,
    DiscoveredPostStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)


def fan_out_post_to_multiple_sales(
    db: Session,
    *,
    post_id: str,
    catalog_adapter: CatalogAdapter,
    max_sales: int | None = None,
    stagger_seconds: int | None = None,
    promo_code: str | None = None,
) -> dict[str, Any]:
    """
    Create distinct persona-specific `GROUP_COMMENT` tasks (each with unique text + unique Spec-Card PNG)
    for up to `max_sales` active personal Sale accounts targeting the same `DiscoveredPost`.
    """
    post = db.get(DiscoveredPost, post_id)
    if post is None:
        raise ValueError(f"DiscoveredPost {post_id} not found")
    if not post.fb_post_id:
        return {"ok": False, "error": "POST_MISSING_FB_POST_ID", "tasks_created": []}

    snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.is_stale():
        return {"ok": False, "error": "BLOCKED_CATALOG_STALE", "tasks_created": []}

    limit_sales = max(1, min(10, int(max_sales or settings.multi_sale_max_sales_per_post or 3)))
    stagger = max(0, int(stagger_seconds if stagger_seconds is not None else settings.multi_sale_stagger_seconds))

    active_sales = (
        db.query(Account)
        .filter(
            Account.channel_type == ChannelType.PERSONAL.value,
            Account.status == AccountStatus.ACTIVE.value,
            Account.stop_flag.is_(False),
        )
        .order_by(Account.id)
        .all()
    )
    if not active_sales:
        return {"ok": False, "error": "NO_ACTIVE_SALE_ACCOUNTS", "tasks_created": []}

    # Prioritize distinct personas first so comments read naturally different
    seen_personas: set[str] = set()
    ordered_sales: list[Account] = []
    remainder: list[Account] = []
    for acc in active_sales:
        pid = acc.persona_id or "sale_1"
        if pid not in seen_personas:
            seen_personas.add(pid)
            ordered_sales.append(acc)
        else:
            remainder.append(acc)
    selected_sales = (ordered_sales + remainder)[:limit_sales]

    ai = StatelessAIOrchestrator()
    stable_author_id = normalize_stable_author_id(post.author_id) or f"fb_multi_{post.id}"
    created_items: list[dict[str, Any]] = []
    used_texts: set[str] = set()

    for idx, acc in enumerate(selected_sales):
        idem_key = f"comment:{post.fb_post_id}:{acc.id}"
        if db.query(Task).filter(Task.idempotency_key == idem_key).first() is not None:
            continue

        persona_id = acc.persona_id or f"sale_{(idx % 5) + 1}"
        ok, ai_output, _info = ai.execute_stateless_workflow(
            db,
            account_id=acc.id,
            entity_id=f"{post.id}:{acc.id}",
            task_type="comment",
            persona_id=persona_id,
            customer_text=post.content_text or "",
            catalog_adapter=catalog_adapter,
        )
        if not ok or not ai_output:
            continue

        allowed_tpls = get_allowed_template_ids(db, persona_id=persona_id, task_type="comment")
        render_res = render_and_validate_ai_output(
            ai_output=ai_output,
            allowed_templates=allowed_tpls,
            catalog_adapter=catalog_adapter,
            customer_source_text=post.content_text or "",
        )
        if not render_res.passed or not render_res.rendered_text:
            continue

        comment_text = render_res.rendered_text
        # Guarantee wording diversity even if two accounts happen to share a fallback template
        if comment_text in used_texts:
            suffixes = [
                " Anh/chị cần xem ảnh thật hoặc video test máy nhắn em gửi liền ạ!",
                " Bên CitiLap hỗ trợ đồng kiểm toàn quốc và 1 đổi 1 trong 7 ngày ạ!",
                " Anh/chị ghé 23/40 Tạ Quang Bửu hoặc nhắn em giữ máy đẹp nhé!",
                " Em có hỗ trợ trả góp và miễn phí nâng cấp/cài đặt tại shop ạ!",
            ]
            comment_text = f"{comment_text}\n{suffixes[idx % len(suffixes)]}"
        used_texts.add(comment_text)

        # Generate a unique Spec-Card PNG for this Sale's top recommended SKU
        image_path_str: str | None = None
        if render_res.referenced_skus:
            top_item = snap.items_by_sku.get(render_res.referenced_skus[0])
            if top_item is not None and top_item.status == "CON_HANG":
                png_path = generate_spec_card_png(
                    top_item,
                    persona_id=persona_id,
                    promo_code=promo_code,
                )
                image_path_str = str(png_path)

        task_id = f"tsk_ms_{uuid.uuid4().hex[:10]}"
        task = Task(
            id=task_id,
            account_id=acc.id,
            discovered_post_id=post.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            priority=10 + idx,
            idempotency_key=idem_key,
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps(
                {
                    "fb_post_id": post.fb_post_id,
                    "group_id": post.group_id,
                    "author_id": stable_author_id,
                    "post_url": post.post_url,
                    "text": comment_text,
                    "image_path": image_path_str,
                    "multi_sale_index": idx,
                    "stagger_seconds": idx * stagger,
                },
                ensure_ascii=False,
            ),
            referenced_skus_json=json.dumps(render_res.referenced_skus),
            catalog_snapshot_json=json.dumps(render_res.catalog_snapshot_map),
            expected_policy_v=catalog_adapter.policy_version,
            created_at=utcnow(),
        )
        db.add(task)
        created_items.append(
            {
                "task_id": task_id,
                "account_id": acc.id,
                "persona_id": persona_id,
                "stagger_seconds": idx * stagger,
                "image_path": image_path_str,
                "text_preview": comment_text[:140],
            }
        )

    if created_items:
        post.status = DiscoveredPostStatus.NEW.value
        db.add(
            AuditLog(
                actor="multi_sale_orchestrator",
                action="MULTI_SALE_POST_FAN_OUT",
                result="SUCCEEDED",
                details_json=json.dumps(
                    {
                        "post_id": post.id,
                        "fb_post_id": post.fb_post_id,
                        "sales_count": len(created_items),
                        "accounts": [c["account_id"] for c in created_items],
                    },
                    ensure_ascii=False,
                ),
                created_at=utcnow(),
            )
        )
        db.commit()

    return {
        "ok": True,
        "post_id": post.id,
        "tasks_created_count": len(created_items),
        "tasks_created": created_items,
    }
