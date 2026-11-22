"""Make audit_logs.tokens_in and tokens_out nullable for unknown AI usage (IMP-07b)."""
from __future__ import annotations

import json
from typing import Any

from alembic import op
import sqlalchemy as sa

revision = "0002_ai_usage_nullable"
down_revision = "0001_baseline_schema"
branch_labels = None
depends_on = None

_audit_logs_tbl = sa.table(
    "audit_logs",
    sa.column("id", sa.Integer()),
    sa.column("action", sa.String(length=128)),
    sa.column("details_json", sa.Text()),
    sa.column("tokens_in", sa.Integer()),
    sa.column("tokens_out", sa.Integer()),
)


def _parse_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _resolve_workflow_token_columns(details_json: str | None) -> tuple[int | None, int | None]:
    """
    Derive (tokens_in, tokens_out) strictly from details_json usage metadata:
    - explicit non_billable -> (0, 0)
    - usage_status == "known" and usage_complete is not False with valid non-negative ints -> (in, out)
    - missing/malformed/unknown/incomplete -> (None, None) (never promote legacy placeholder numbers)
    """
    if not details_json:
        return None, None
    try:
        details: Any = json.loads(details_json)
    except Exception:
        return None, None
    if not isinstance(details, dict):
        return None, None

    usage_status = details.get("usage_status")
    usage_complete = details.get("usage_complete")

    if usage_status == "non_billable":
        return 0, 0

    if usage_status == "known" and usage_complete is not False:
        raw_in = (
            details["known_tokens_in"]
            if "known_tokens_in" in details
            else details.get("tokens_in")
        )
        raw_out = (
            details["known_tokens_out"]
            if "known_tokens_out" in details
            else details.get("tokens_out")
        )
        t_in = _parse_non_negative_int(raw_in)
        t_out = _parse_non_negative_int(raw_out)
        if t_in is not None and t_out is not None:
            return t_in, t_out

    return None, None


def upgrade() -> None:
    with op.batch_alter_table("audit_logs") as batch_op:
        batch_op.alter_column(
            "tokens_in",
            existing_type=sa.Integer(),
            existing_nullable=False,
            nullable=True,
        )
        batch_op.alter_column(
            "tokens_out",
            existing_type=sa.Integer(),
            existing_nullable=False,
            nullable=True,
        )

    # Online backfill: normalize legacy/unknown WORKFLOW_* rows to NULL without touching non-AI rows.
    # Offline (--sql) mode emits DDL only because no live cursor exists for JSON row inspection.
    if not op.get_context().as_sql:
        bind = op.get_bind()
        rows = bind.execute(
            sa.select(
                _audit_logs_tbl.c.id,
                _audit_logs_tbl.c.action,
                _audit_logs_tbl.c.details_json,
                _audit_logs_tbl.c.tokens_in,
                _audit_logs_tbl.c.tokens_out,
            ).where(_audit_logs_tbl.c.action.like("WORKFLOW_%"))
        ).all()
        for row_id, action, details_json, cur_in, cur_out in rows:
            if not isinstance(action, str) or not action.startswith("WORKFLOW_"):
                continue
            target_in, target_out = _resolve_workflow_token_columns(details_json)
            if cur_in != target_in or cur_out != target_out:
                bind.execute(
                    sa.update(_audit_logs_tbl)
                    .where(_audit_logs_tbl.c.id == row_id)
                    .values(tokens_in=target_in, tokens_out=target_out)
                )


def downgrade() -> None:
    # ponytail: Baseline 0001 enforces NOT NULL on audit_logs.tokens_in/tokens_out, so downgrade
    # coerces NULL column values to placeholder 0 to preserve all rows/history without modifying
    # details_json (keeping unknown/legacy WORKFLOW_* metadata unknown and non-AI rows excluded
    # from AI cost). Re-upgrading to 0002 restores NULL on unknown/legacy WORKFLOW_* rows.
    op.execute(
        sa.update(_audit_logs_tbl)
        .where(_audit_logs_tbl.c.tokens_in.is_(None))
        .values(tokens_in=0)
    )
    op.execute(
        sa.update(_audit_logs_tbl)
        .where(_audit_logs_tbl.c.tokens_out.is_(None))
        .values(tokens_out=0)
    )
    with op.batch_alter_table("audit_logs") as batch_op:
        batch_op.alter_column(
            "tokens_in",
            existing_type=sa.Integer(),
            existing_nullable=True,
            nullable=False,
        )
        batch_op.alter_column(
            "tokens_out",
            existing_type=sa.Integer(),
            existing_nullable=True,
            nullable=False,
        )
