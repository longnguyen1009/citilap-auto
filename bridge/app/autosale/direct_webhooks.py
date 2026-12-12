"""
Zero-Token Direct Webhook Tool Execution (adapted from Javis OS v0.711.0 #2229).

Allows trusted external webhooks (e.g. website order forms, Google Forms, CRM triggers)
to invoke an allowlisted CitiLap operational tool directly without passing through an LLM:
- Zero AI token cost & zero LLM latency.
- Strict tool allowlist (`analyze_catalog_and_demand`, `find_reverse_demand_matches`,
  `schedule_or_run_followups`, `generate_spec_card`, `zalo_oa_send_message`).
- Honors `STOP_ALL` and fail-closed `X-CitiLap-Webhook-Secret` HMAC/token verification.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.connectors.secrets_store import decrypt_secret, encrypt_secret
from app.core.engine import is_stop_all_enabled
from app.core.models import AuditLog, utcnow

ALLOWED_DIRECT_WEBHOOK_TOOLS = frozenset(
    {
        "analyze_catalog_and_demand",
        "find_reverse_demand_matches",
        "schedule_or_run_followups",
        "generate_spec_card",
        "zalo_oa_send_message",
    }
)

_rules_lock = threading.Lock()


def _rules_path() -> Path:
    base = Path(settings.connectors_state_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base / "direct_webhooks.json"


def _read_rules_raw() -> dict[str, dict[str, Any]]:
    fp = _rules_path()
    if not fp.is_file():
        return {}
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_rules_raw(data: dict[str, dict[str, Any]]) -> None:
    fp = _rules_path()
    fp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(fp, 0o600)
    except OSError:
        pass


def list_direct_webhook_rules() -> list[dict[str, Any]]:
    with _rules_lock:
        raw = _read_rules_raw()
    out: list[dict[str, Any]] = []
    for rid, r in raw.items():
        if not isinstance(r, dict):
            continue
        out.append(
            {
                "id": rid,
                "name": str(r.get("name") or rid),
                "tool_name": str(r.get("tool_name") or ""),
                "enabled": bool(r.get("enabled", True)),
                "has_secret": bool(r.get("secret_enc")),
                "default_args": r.get("default_args") if isinstance(r.get("default_args"), dict) else {},
                "created_at": str(r.get("created_at") or ""),
            }
        )
    return out


def upsert_direct_webhook_rule(
    *,
    name: str,
    tool_name: str,
    rule_id: str | None = None,
    secret: str | None = None,
    enabled: bool = True,
    default_args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_tool = str(tool_name or "").strip()
    if clean_tool not in ALLOWED_DIRECT_WEBHOOK_TOOLS:
        raise ValueError(f"TOOL_NOT_ALLOWED_FOR_DIRECT_WEBHOOK:{clean_tool}")

    rid = (rule_id or f"wh_{uuid.uuid4().hex[:8]}").strip()[:48]
    raw_secret = (secret or "").strip() or secrets.token_urlsafe(24)

    with _rules_lock:
        raw = _read_rules_raw()
        raw_prev = raw.get(rid)
        prev: dict[str, Any] = raw_prev if isinstance(raw_prev, dict) else {}
        secret_enc = (
            encrypt_secret(raw_secret)
            if (secret or not prev.get("secret_enc"))
            else str(prev["secret_enc"])
        )
        raw_def = prev.get("default_args")
        fallback_args: dict[str, Any] = raw_def if isinstance(raw_def, dict) else {}
        raw[rid] = {
            "name": (name or rid).strip()[:100],
            "tool_name": clean_tool,
            "enabled": bool(enabled),
            "secret_enc": secret_enc,
            "default_args": dict(default_args or fallback_args),
            "created_at": str(prev.get("created_at") or utcnow().isoformat()),
        }
        _write_rules_raw(raw)

    return {
        "ok": True,
        "id": rid,
        "name": (name or rid).strip()[:100],
        "tool_name": clean_tool,
        "enabled": bool(enabled),
        "secret": raw_secret if (secret or not prev.get("secret_enc")) else "(unchanged)",
    }


def delete_direct_webhook_rule(rule_id: str) -> bool:
    with _rules_lock:
        raw = _read_rules_raw()
        existed = rule_id in raw
        raw.pop(rule_id, None)
        _write_rules_raw(raw)
        return existed


def execute_direct_webhook(
    db: Session,
    *,
    rule_id: str,
    provided_secret: str | None,
    payload: dict[str, Any],
    catalog_adapter: CatalogAdapter,
) -> tuple[int, dict[str, Any]]:
    """
    Verify per-rule secret in constant time and execute the configured tool directly (0 AI tokens).
    Returns `(http_status_code, result_dict)`.
    """
    with _rules_lock:
        raw = _read_rules_raw()
    rule = raw.get(rule_id)
    if not isinstance(rule, dict):
        return 404, {"ok": False, "error": "DIRECT_WEBHOOK_RULE_NOT_FOUND"}
    if not rule.get("enabled", True):
        return 403, {"ok": False, "error": "DIRECT_WEBHOOK_RULE_DISABLED"}

    expected_secret = decrypt_secret(str(rule.get("secret_enc") or "")).strip()
    sup = str(provided_secret or "").strip()
    if not expected_secret or not sup or not hmac.compare_digest(sup.encode("utf-8"), expected_secret.encode("utf-8")):
        return 401, {"ok": False, "error": "DIRECT_WEBHOOK_SECRET_INVALID"}

    tool_name = str(rule.get("tool_name") or "").strip()
    if tool_name not in ALLOWED_DIRECT_WEBHOOK_TOOLS:
        return 400, {"ok": False, "error": "TOOL_NOT_ALLOWED"}

    merged_args: dict[str, Any] = {}
    if isinstance(rule.get("default_args"), dict):
        merged_args.update(rule["default_args"])
    if isinstance(payload, dict):
        merged_args.update(payload)

    res: dict[str, Any]
    if tool_name == "analyze_catalog_and_demand":
        from app.autosale.market_radar import compute_market_demand_report

        days = max(1, min(365, int(merged_args.get("days") or 30)))
        res = {"ok": True, "report": compute_market_demand_report(db, catalog_adapter=catalog_adapter, days=days)}
    elif tool_name == "find_reverse_demand_matches":
        from app.autosale.reverse_matching import find_reverse_demand_matches

        matches = find_reverse_demand_matches(
            db,
            catalog_adapter=catalog_adapter,
            sku_filter=str(merged_args.get("sku_filter") or "").strip() or None,
            min_score=max(0, min(100, int(merged_args.get("min_score") or 55))),
            limit=max(1, min(50, int(merged_args.get("limit") or 20))),
        )
        res = {"ok": True, "matches_count": len(matches), "matches": matches}
    elif tool_name == "schedule_or_run_followups":
        if is_stop_all_enabled(db):
            return 200, {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
        from app.autosale.followups import process_due_followups

        res = process_due_followups(db, catalog_adapter=catalog_adapter, autonomous_send=False)
    elif tool_name == "generate_spec_card":
        from app.autosale.spec_card import generate_spec_card_png
        from app.catalog.adapter import CatalogStatus

        sku = str(merged_args.get("sku") or "").strip()
        persona_id = str(merged_args.get("persona_id") or "sale_1").strip()
        if not sku:
            return 400, {"ok": False, "error": "MISSING_SKU"}
        snap = catalog_adapter.get_snapshot()
        item = snap.items_by_sku.get(sku)
        if item is None:
            return 404, {"ok": False, "error": f"SKU_NOT_FOUND:{sku}"}
        if item.status != CatalogStatus.CON_HANG.value:
            return 400, {"ok": False, "error": f"SKU_NOT_SELLABLE:{sku}:{item.status}"}
        out_path = generate_spec_card_png(item, persona_id=persona_id)
        res = {"ok": True, "sku": item.sku, "file_path": str(out_path)}
    else:
        # zalo_oa_send_message
        if is_stop_all_enabled(db):
            return 200, {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
        from app.connectors.oa_tiktok import zalo_oa_send_message

        res = zalo_oa_send_message(
            db,
            recipient_user_id=str(merged_args.get("user_id") or merged_args.get("recipient_user_id") or "").strip(),
            message=str(merged_args.get("message") or "").strip(),
            oa_id=str(merged_args.get("oa_id") or "").strip() or None,
            connection_id=str(merged_args.get("connection_id") or "").strip() or None,
        )

    db.add(
        AuditLog(
            actor="direct_webhook",
            action=f"DIRECT_WEBHOOK_{tool_name.upper()}",
            result="SUCCEEDED" if res.get("ok", True) else "FAILED",
            details_json=json.dumps({"rule_id": rule_id, "tool_name": tool_name, "tokens_used": 0}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()
    return 200, {"ok": bool(res.get("ok", True)), "rule_id": rule_id, "tool_name": tool_name, "tokens_used": 0, "result": res}
