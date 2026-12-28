"""FastAPI Application Assembly for CitiLap Auto Bridge & Control Plane."""
from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.api.routes_autosale import router as autosale_router
from app.api.routes_brain import router as brain_router
from app.api.routes_connections import router as connections_router
from app.api.routes_desk import alias_router as desk_alias_router, router as desk_router
from app.api.routes_integrations import router as integrations_router
from app.api.routes_inbox_v2 import router as inbox_v2_router
from app.api.routes_ops import router as ops_router
from app.api.routes_ui import router as ui_router
from app.api.state import catalog_adapter, seed_initial_demo_data
from app.api.templating import STATIC_DIR
from app.core.engine import (
    clear_stale_idle_account_locks,
    mark_crashed_sending_tasks_uncertain,
)
from app.db import SessionLocal, get_db, init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.config import settings
    from app.core.mini_pc import worker_owner

    with worker_owner() if settings.bridge_process_role == "all" else nullcontext():
        async with _runtime(app):
            yield


@asynccontextmanager
async def _runtime(app: FastAPI):
    from app.config import settings
    from app.core.desk_sync import DeskSyncDbTailer
    from app.core.mini_pc import periodic_maintenance
    from app.core.realtime_bus import stop_realtime_bridge
    from app.core.startup_sync import sync_coordinator
    from app.core.worker import worker_manager

    role = settings.bridge_process_role
    if role == "worker_only":
        raise RuntimeError("worker_only cannot serve the API")
    worker_manager.orchestrator.catalog_adapter = catalog_adapter
    init_db()
    with SessionLocal() as session:
        # On startup, transition any orphaned SENDING tasks to UNCERTAIN (05-data-and-contracts.md §1.3)
        if role == "all":
            mark_crashed_sending_tasks_uncertain(session)
            clear_stale_idle_account_locks(session, actor="app_startup")
        seed_initial_demo_data(session)
        from app.autosale.inbox_pro import ensure_inbox_pro_defaults

        ensure_inbox_pro_defaults(session)
        from app.core.desk_collab import load_multisale_runtime_policy

        load_multisale_runtime_policy(session)
        if role == "all":
            worker_manager.restore_persisted_state(session)

    db_tailer: DeskSyncDbTailer | None = None
    if role == "api_only":
        db_tailer = DeskSyncDbTailer(session_factory=SessionLocal, poll_interval_seconds=0.5)
        db_tailer.start()
    else:
        worker_manager.start_omnichannel_sync_daemon()
        sync_coordinator.start_background_7d_sync()
    try:
        with periodic_maintenance(SessionLocal):
            yield
    finally:
        if db_tailer is not None:
            db_tailer.stop()
        if role != "api_only":
            worker_manager.stop()
            sync_coordinator.stop()
            worker_manager.stop_omnichannel_sync_daemon()
        stop_realtime_bridge()


app = FastAPI(
    title="CitiLap Auto Bridge & Admin API",
    version="2.0.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(ui_router)
app.include_router(ops_router)
app.include_router(autosale_router)
app.include_router(brain_router)
app.include_router(connections_router)
app.include_router(desk_router)
app.include_router(desk_alias_router)
app.include_router(inbox_v2_router)
app.include_router(integrations_router)

__all__ = [
    "CSRF_COOKIE_NAME",
    "SESSION_COOKIE_NAME",
    "SessionLocal",
    "app",
    "catalog_adapter",
    "get_db",
    "init_db",
    "seed_initial_demo_data",
]
