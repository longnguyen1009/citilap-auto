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

    args = parser.parse_args(argv)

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

    if args.command == "worker":
        import json
        import time
        from app.api import seed_initial_demo_data
        from app.core.worker import worker_manager

        with SessionLocal() as session:
            seed_initial_demo_data(session)

        if args.once:
            res = worker_manager.run_single_cycle()
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        print(f"[bridge-cli] Worker loop started (interval={args.interval}s). Ctrl+C to stop.")
        try:
            while True:
                res = worker_manager.run_single_cycle()
                print(json.dumps(res, ensure_ascii=False))
                time.sleep(max(3.0, float(args.interval)))
        except KeyboardInterrupt:
            print("[bridge-cli] Worker stopped cleanly.")
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
