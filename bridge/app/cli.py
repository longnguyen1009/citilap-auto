"""Bridge CLI Tool for Post-Restore Quarantine, Canary Checks, and Server Startup (05-data-and-contracts.md §4.3)."""
from __future__ import annotations

import argparse
import sys

from contextlib import contextmanager
from typing import Iterator

import uvicorn
from sqlalchemy.orm import Session, sessionmaker

from app.core.engine import (
    post_restore_quarantine,
    set_stop_all,
)
from app.db import SessionLocal, init_db, make_engine
from app.supervisor import supervisor


@contextmanager
def _open_cli_session(database_url: str | None = None) -> Iterator[Session]:
    """Open either the default SessionLocal or an explicit target database URL (IMP-09)."""
    if database_url is None or not database_url.strip():
        init_db()
        with SessionLocal() as session:
            yield session
        return

    target_url = database_url.strip()
    eng = make_engine(target_url)
    try:
        init_db(target_engine=eng)
        factory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
        with factory() as session:
            yield session
    finally:
        eng.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bridge-cli", description="CitiLap Auto Bridge CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Command 1: post-restore-quarantine
    p_quarantine = subparsers.add_parser(
        "post-restore-quarantine",
        help="Enforce STOP_ALL=TRUE and transition all pre-restore PENDING/LEASED/SENDING tasks to QUARANTINED_RESTORE",
    )
    p_quarantine.add_argument(
        "--set-stop-all",
        action="store_true",
        default=True,
        help="Set STOP_ALL=TRUE before quarantining tasks (default: True)",
    )
    p_quarantine.add_argument(
        "--database-url",
        default=None,
        help="Explicit target DATABASE_URL for post-restore quarantine (IMP-09)",
    )

    # Command 2: stop-all
    p_stop = subparsers.add_parser("stop-all", help="Enable or disable global STOP_ALL flag")
    p_stop.add_argument("--disable", action="store_true", help="Disable STOP_ALL to resume")
    p_stop.add_argument(
        "--database-url",
        default=None,
        help="Explicit target DATABASE_URL for STOP_ALL mutation",
    )

    # Command 3: canary
    p_canary = subparsers.add_parser("canary", help="Run selector canary health check")
    p_canary.add_argument(
        "--account-id",
        default=None,
        help="Account ID with an active Playwright browser context to inspect",
    )
    p_canary.add_argument(
        "--observed-selector",
        action="append",
        dest="observed_selectors",
        default=None,
        help="Explicitly observed DOM selector(s); if omitted without active browser context, reports UNVERIFIED/NOT_RUN",
    )

    # Command 4: poc-check
    subparsers.add_parser("poc-check", help="Run offline PoC readiness verification suite")

    shadow = subparsers.add_parser("sales-shadow", help="Preview one AI decision without creating a send task")
    shadow.add_argument("purpose", choices=("stock", "followup", "group"))
    shadow.add_argument("source_id", help="Conversation ID, follow-up schedule ID or shadow post ID")

    # Command 5: kpi-report
    subparsers.add_parser("kpi-report", help="Print business KPI and baseline comparison report")

    # Command 6: serve
    p_serve = subparsers.add_parser("serve", help="Run FastAPI Bridge server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)

    # Command 7: worker
    p_worker = subparsers.add_parser("worker", help="Run Playwright/Meta background worker loop")
    p_worker.add_argument("--interval", type=float, default=15.0)
    p_worker.add_argument("--once", action="store_true", help="Run a single orchestration cycle and exit")

    # Command 8: automation-status
    p_auto_st = subparsers.add_parser(
        "automation-status",
        help="Print opt-in background automation job status, STOP_ALL, and autonomy level as JSON",
    )
    p_auto_st.add_argument("--database-url", default=None, help="Explicit target DATABASE_URL")

    # Command 9: reconcile-automation
    p_auto_rec = subparsers.add_parser(
        "reconcile-automation",
        help="Reconcile a RUNNING/UNCERTAIN/FAILED automation job (requires job OFF, STOP_ALL ON, --ack, and token)",
    )
    p_auto_rec.add_argument("--job", required=True, help="Automation job name (due_followups | ai_director_cycle)")
    p_auto_rec.add_argument("--expected-run-token", default=None, help="Expected persisted run_token")
    p_auto_rec.add_argument(
        "--ack",
        action="store_true",
        default=False,
        help="Confirm operator verified worker process/outcome (opens next window, does NOT replay UNCERTAIN sends)",
    )
    p_auto_rec.add_argument("--actor", default="bridge-cli", help="Audit actor name")
    p_auto_rec.add_argument("--database-url", default=None, help="Explicit target DATABASE_URL")

    # Command 10: doctor
    p_doc = subparsers.add_parser(
        "doctor",
        help="Run offline operator readiness diagnostics (DB tables, STOP_ALL, auth token, catalog, UNCERTAIN counts)",
    )
    p_doc.add_argument("--database-url", default=None, help="Explicit target DATABASE_URL")

    # Command 11: canary-17b-preflight
    p_c17b = subparsers.add_parser(
        "canary-17b-preflight",
        help="Read-only preflight and marker receipt audit for Phase 17B live canary (never sends messages)",
    )
    p_c17b.add_argument("--marker", default="", help="Optional canary marker code to verify inbound/outbound receipts")
    p_c17b.add_argument(
        "--expected-channels",
        default="",
        help="Optional comma-separated channel names expected for the marker (e.g. ZALO,FANPAGE)",
    )
    p_c17b.add_argument("--database-url", default=None, help="Explicit target DATABASE_URL")

    args = parser.parse_args(argv)
    from app.config import settings

    if (args.command, settings.bridge_process_role) in {("worker", "api_only"), ("serve", "worker_only")}:
        parser.error(f"{args.command} incompatible with BRIDGE_PROCESS_ROLE={settings.bridge_process_role}")

    if args.command == "post-restore-quarantine":
        with _open_cli_session(args.database_url) as session:
            count = post_restore_quarantine(session, enforce_stop_all=args.set_stop_all)
            print(f"[bridge-cli] STOP_ALL=TRUE set. Quarantined {count} tasks to QUARANTINED_RESTORE.")
        return 0

    if args.command == "stop-all":
        with _open_cli_session(args.database_url) as session:
            enabled = not args.disable
            set_stop_all(session, enabled=enabled, actor="bridge-cli")
            print(f"[bridge-cli] STOP_ALL set to {enabled}")
        return 0

    if args.command == "canary":
        with _open_cli_session() as session:
            ok, msg = supervisor.run_canary_selector_check(
                session,
                simulated_dom_selectors=args.observed_selectors,
                account_id=args.account_id,
            )
            print(f"[bridge-cli] Canary check: ok={ok}, msg={msg}")
            return 0 if ok else 1

    if args.command == "automation-status":
        import json
        from app.core.engine import is_stop_all_enabled
        from app.core.worker import get_automation_jobs_status

        with _open_cli_session(args.database_url) as session:
            payload = {
                "ok": True,
                "stop_all": is_stop_all_enabled(session),
                "autonomy_level": settings.ai_autonomy_level,
                "jobs": get_automation_jobs_status(session),
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if args.command == "reconcile-automation":
        import json
        from app.core.worker import reconcile_automation_job

        with _open_cli_session(args.database_url) as session:
            try:
                res = reconcile_automation_job(
                    session,
                    job_name=str(args.job).strip(),
                    expected_run_token=(str(args.expected_run_token).strip() if args.expected_run_token else None),
                    owner_acknowledged=bool(args.ack),
                    actor=str(args.actor or "bridge-cli"),
                )
            except ValueError as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                return 2
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1

    if args.command == "doctor":
        import json
        from sqlalchemy import inspect
        from app.catalog.adapter import CatalogAdapter
        from app.core.engine import is_stop_all_enabled
        from app.core.models import Account, AccountStatus, AIAgentDecision, Task, TaskStatus
        from app.core.worker import get_automation_jobs_status

        with _open_cli_session(args.database_url) as session:
            insp = inspect(session.connection())
            required_aux = (
                "task_schedules",
                "attribution_mentions",
                "attribution_won_orders",
                "automation_job_states",
                "desk_sync_events",
                "desk_users",
                "desk_sessions",
                "desk_conversation_assignments",
                "desk_draft_learning_candidates",
            )
            missing_aux = [t for t in required_aux if not insp.has_table(t)]
            active_accounts = (
                session.query(Account)
                .filter(Account.status == AccountStatus.ACTIVE.value, Account.stop_flag.is_(False))
                .count()
            )
            uncertain_tasks = (
                session.query(Task).filter(Task.status == TaskStatus.UNCERTAIN.value).count()
            )
            uncertain_decisions = (
                session.query(AIAgentDecision).filter(AIAgentDecision.status == "UNCERTAIN").count()
            )
            jobs = get_automation_jobs_status(session)
            jobs_needing_reconcile = [j["job_name"] for j in jobs if j.get("needs_reconcile")]

            cat = CatalogAdapter()
            snap = cat.prepare_snapshot()
            catalog_stale = snap is None or cat.is_stale()
            sellable_count = len(cat.get_sellable_items(limit=200)) if not catalog_stale else 0

            report = {
                "ok": not missing_aux,
                "stop_all": is_stop_all_enabled(session),
                "admin_token_configured": bool(settings.admin_api_token.strip()),
                "bridge_process_role": settings.bridge_process_role,
                "redis_configured": bool((settings.redis_url or "").strip()),
                "ai_provider_mode": settings.ai_provider_mode,
                "ai_autonomy_level": settings.ai_autonomy_level,
                "missing_auxiliary_tables": missing_aux,
                "active_accounts_count": active_accounts,
                "uncertain_tasks_count": uncertain_tasks,
                "uncertain_decisions_count": uncertain_decisions,
                "automation_jobs_needing_reconcile": jobs_needing_reconcile,
                "catalog_stale": catalog_stale,
                "catalog_sellable_count": sellable_count,
            }
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0 if report["ok"] else 1

    if args.command == "canary-17b-preflight":
        import json
        from app.core.observability_rollout import (
            build_canary_17b_preflight,
            verify_canary_17b_marker_receipt,
        )

        with _open_cli_session(args.database_url) as session:
            preflight = build_canary_17b_preflight(session)
            c17b_payload: dict[str, object] = {"preflight": preflight}
            marker = str(args.marker or "").strip()
            expected_channels = [
                ch.strip() for ch in str(args.expected_channels or "").split(",") if ch.strip()
            ]
            exit_code = 0
            if marker:
                try:
                    receipt = verify_canary_17b_marker_receipt(
                        session, marker, expected_channels=expected_channels
                    )
                except ValueError as exc:
                    print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                    return 2
                c17b_payload["marker_receipt"] = receipt
                if not receipt["passed"]:
                    exit_code = 1
            print(json.dumps(c17b_payload, indent=2, ensure_ascii=False))
            return exit_code

    if args.command == "sales-shadow":
        import json
        from app.api.state import catalog_adapter
        from app.autosale.shadow import preview

        with SessionLocal() as session:
            result = preview(session, catalog_adapter, args.purpose, args.source_id)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["ok"] else 1

    if args.command == "worker":
        from app.core.mini_pc import worker_owner

        with worker_owner():
            return _run_worker(args)

    init_db()

    if args.command == "poc-check":
        import json
        from app.api import catalog_adapter, seed_initial_demo_data
        from app.core.poc_runner import run_offline_poc_suite

        with SessionLocal() as session:
            seed_initial_demo_data(session)
            res = run_offline_poc_suite(session, catalog_adapter)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "kpi-report":
        import json
        from app.core.kpi import compute_business_kpi_report

        with SessionLocal() as session:
            rep = compute_business_kpi_report(session)
            print(json.dumps(rep.__dict__, indent=2, ensure_ascii=False))
        return 0

    if args.command == "serve":
        uvicorn.run("app.api:app", host=args.host, port=args.port, reload=False)
        return 0

    return 1


def _run_worker(args: argparse.Namespace) -> int:
    import json
    import time
    from app.api import seed_initial_demo_data
    from app.core.desk_collab import load_multisale_runtime_policy
    from app.core.engine import clear_stale_idle_account_locks, mark_crashed_sending_tasks_uncertain
    from app.core.worker import worker_manager

    init_db()
    with SessionLocal() as session:
        mark_crashed_sending_tasks_uncertain(session)
        clear_stale_idle_account_locks(session, actor="worker_startup")
        seed_initial_demo_data(session)
        load_multisale_runtime_policy(session)

    if args.once:
        res = worker_manager.run_single_cycle()
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    print(f"[bridge-cli] Worker loop started (interval={args.interval}s). Ctrl+C to stop.")
    from app.core.mini_pc import maintenance_tick

    worker_manager.start_omnichannel_sync_daemon()
    try:
        while True:
            res = worker_manager.run_single_cycle()
            for job in ("sla", "media"):
                res.update(maintenance_tick(SessionLocal, job))
            print(json.dumps(res, ensure_ascii=False))
            time.sleep(max(3.0, float(args.interval)))
    except KeyboardInterrupt:
        print("[bridge-cli] Worker stopped cleanly.")
        return 0
    finally:
        worker_manager.stop_omnichannel_sync_daemon()


if __name__ == "__main__":
    sys.exit(main())
