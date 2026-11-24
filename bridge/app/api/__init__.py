"""FastAPI Application Assembly for CitiLap Auto Bridge & Control Plane."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.api.routes_autosale import router as autosale_router
from app.api.routes_brain import router as brain_router
from app.api.routes_connections import router as connections_router
from app.api.routes_integrations import router as integrations_router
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
    init_db()
    with SessionLocal() as session:
        # On startup, transition any orphaned SENDING tasks to UNCERTAIN (05-data-and-contracts.md §1.3)
        mark_crashed_sending_tasks_uncertain(session)
        clear_stale_idle_account_locks(session, actor="app_startup")
        seed_initial_demo_data(session)
    yield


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
