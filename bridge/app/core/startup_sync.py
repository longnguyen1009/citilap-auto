"""Unified 7-Day Startup & Incremental Omnichannel History Sync Coordinator."""
from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.orm import Session

import app.db as db_mod
from app.config import settings
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    ExternalConnection,
    SyncCheckpoint,
    utcnow,
)
from app.core.realtime_bus import publish_realtime_event


class UnifiedSyncCoordinator:
    """
    Coordinates automatic 7-day history sync across Meta Fanpage, Pancake, Zalo,
    Chatwoot 2-way, and logged-in Personal Messenger sessions on app startup and manual triggers.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._phase = "IDLE"  # IDLE | SYNCING | SYNCED | PARTIAL_ERROR
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self._total_sources = 0
        self._completed_sources = 0
        self._conversations_synced = 0
        self._messages_synced = 0
        self._last_error: str | None = None
        self._sources_snapshot: list[dict[str, Any]] = []

    def _upsert_checkpoint(
        self,
        db: Session,
        *,
        checkpoint_id: str,
        source_type: str,
        target_id: str,
        status: str,
        lookback_days: int,
        initial_7d_done: bool | None = None,
        last_cursor: str | None = None,
        cutoff_since_utc: Any = None,
        convs_delta: int = 0,
        msgs_delta: int = 0,
        last_error: str | None = None,
    ) -> None:
        if not inspect(db.connection()).has_table(SyncCheckpoint.__tablename__):
            return
        now_dt = utcnow()
        row = db.get(SyncCheckpoint, checkpoint_id)
        if row is None:
            row = SyncCheckpoint(
                id=checkpoint_id[:128],
                source_type=source_type[:32],
                target_id=target_id[:128],
                status=status[:24],
                lookback_days=int(lookback_days),
                initial_7d_done=bool(initial_7d_done) if initial_7d_done is not None else False,
                last_cursor=last_cursor[:512] if last_cursor else None,
                cutoff_since_utc=cutoff_since_utc,
                last_synced_at=now_dt if status == "SYNCED" else None,
                conversations_synced=max(0, int(convs_delta)),
                messages_synced=max(0, int(msgs_delta)),
                last_error=last_error[:500] if last_error else None,
                updated_at=now_dt,
            )
            db.add(row)
        else:
            row.status = status[:24]
            row.lookback_days = int(lookback_days)
            if initial_7d_done is not None:
                row.initial_7d_done = bool(initial_7d_done)
            if last_cursor:
                row.last_cursor = last_cursor[:512]
            if cutoff_since_utc is not None:
                row.cutoff_since_utc = cutoff_since_utc
            if status == "SYNCED":
                row.last_synced_at = now_dt
            row.conversations_synced = int(row.conversations_synced or 0) + max(0, int(convs_delta))
            row.messages_synced = int(row.messages_synced or 0) + max(0, int(msgs_delta))
            row.last_error = last_error[:500] if last_error else None
            row.updated_at = now_dt
        db.commit()

    def _emit_sync_event(self, event_type: str) -> None:
        publish_realtime_event(
            topic="sync",
            event_type=event_type,
            data=self.status(db=None),
        )

    def run_7d_sync_once(
        self,
        session_factory: Any | None = None,
        *,
        lookback_days: int | None = None,
        meta_client: Any | None = None,
        pancake_client: Any | None = None,
        chatwoot_client: Any | None = None,
    ) -> dict[str, Any]:
        """Run one full 7-day history catch-up pass across all configured channels."""
        factory = session_factory or db_mod.SessionLocal
        days = max(1, min(90, int(lookback_days or settings.sync_history_lookback_days or 7)))
        cutoff_dt = utcnow() - timedelta(days=days)

        with self._lock:
            if self._running:
                return {"ok": True, "already_running": True, **self.status(db=None)}
            self._running = True
            self._phase = "SYNCING"
            self._started_at = utcnow().isoformat()
            self._finished_at = None
            self._completed_sources = 0
            self._conversations_synced = 0
            self._messages_synced = 0
            self._last_error = None
            self._sources_snapshot = []

        tasks_list: list[tuple[str, str, str, dict[str, Any]]] = []
        try:
            with factory() as s:
                conns = (
                    s.query(ExternalConnection)
                    .filter(ExternalConnection.enabled.is_(True))
                    .order_by(ExternalConnection.created_at.asc())
                    .all()
                )
                for c in conns:
                    if c.connector_type in ("meta_page", "pancake_chat", "zalo_personal", "zalo_ctdozlite"):
                        tasks_list.append(
                            (
                                f"{c.connector_type}:{c.id}",
                                c.connector_type,
                                c.label or c.id,
                                {"connection_id": c.id, "home_dir": c.home_dir},
                            )
                        )
                if settings.chatwoot_api_access_token.strip() or chatwoot_client is not None:
                    tasks_list.append(
                        ("chatwoot:default", "chatwoot", "Chatwoot 2 chiều", {})
                    )
                personal_accs = (
                    s.query(Account)
                    .filter(
                        Account.channel_type == ChannelType.PERSONAL.value,
                        Account.stop_flag.is_(False),
                        Account.status == AccountStatus.ACTIVE.value,
                    )
                    .order_by(Account.id)
                    .all()
                )
                from app.supervisor import supervisor

                for acc in personal_accs:
                    if supervisor.has_live_managed_session(acc.id):
                        tasks_list.append(
                            (
                                f"personal_messenger:{acc.id}",
                                "personal_messenger",
                                acc.name or acc.id,
                                {"account_id": acc.id},
                            )
                        )
        except Exception as exc:
            with self._lock:
                self._running = False
                self._phase = "PARTIAL_ERROR"
                self._last_error = type(exc).__name__
                self._finished_at = utcnow().isoformat()
            self._emit_sync_event("sync_completed")
            return {"ok": False, "error": self._last_error}

        with self._lock:
            self._total_sources = len(tasks_list)
        self._emit_sync_event("sync_started")

        errors: list[str] = []
        source_results: list[dict[str, Any]] = []

        for cp_id, src_type, label, extra in tasks_list:
            if self._stop_event.is_set():
                break
            convs_delta = 0
            msgs_delta = 0
            cursor_out: str | None = None
            err_msg: str | None = None
            src_status = "SYNCED"

            try:
                with factory() as s_src:
                    self._upsert_checkpoint(
                        s_src,
                        checkpoint_id=cp_id,
                        source_type=src_type,
                        target_id=str(extra.get("connection_id") or extra.get("account_id") or "default"),
                        status="SYNCING",
                        lookback_days=days,
                        cutoff_since_utc=cutoff_dt,
                    )

                    if src_type == "meta_page":
                        from app.connectors.meta_graph import sync_meta_page_conversations_to_inbox

                        res = sync_meta_page_conversations_to_inbox(
                            s_src,
                            connection_id=str(extra["connection_id"]),
                            limit_conversations=50,
                            limit_messages_per_conv=30,
                            since_utc=cutoff_dt,
                            max_pages=10,
                            client=meta_client,
                        )
                        if res.get("ok"):
                            convs_delta = int(res.get("conversations_updated") or 0)
                            msgs_delta = int(res.get("imported_messages") or 0)
                            cursor_out = str(res.get("last_cursor") or "") or None
                        else:
                            src_status = "ERROR"
                            err_msg = "Lỗi đồng bộ Meta."

                    elif src_type == "pancake_chat":
                        from app.connectors.pancake_chat import sync_pancake_to_inbox_and_kb

                        res = sync_pancake_to_inbox_and_kb(
                            s_src,
                            connection_id=str(extra["connection_id"]),
                            limit_conversations=100,
                            limit_messages_per_conv=50,
                            also_ingest_kb=True,
                            also_learn_brain=False,
                            since_utc=cutoff_dt,
                            client=pancake_client,
                        )
                        if res.get("ok"):
                            convs_delta = int(res.get("conversations_synced") or 0)
                            msgs_delta = int(res.get("messages_imported") or 0)
                        else:
                            src_status = "ERROR"
                            err_msg = "Lỗi đồng bộ Pancake."

                    elif src_type in ("zalo_personal", "zalo_ctdozlite"):
                        from app.connectors.zalo_mcp import (
                            build_zalo_push_url,
                            sync_zalo_messages_to_inbox,
                            zalo_live_pool,
                        )

                        zid = str(extra["connection_id"])
                        zhome = str(extra.get("home_dir") or "")
                        if src_type == "zalo_personal" and zhome and not settings.offline_test_mode:
                            zalo_live_pool.ensure_running(
                                connection_id=zid,
                                home_dir=zhome,
                                push_url=build_zalo_push_url(zid),
                            )
                        res = sync_zalo_messages_to_inbox(s_src, connection_id=zid, history=src_type == "zalo_ctdozlite")
                        if res.get("ok"):
                            msgs_delta = int(res.get("imported_messages") or 0)
                            convs_delta = int(res.get("conversations_updated") or (1 if msgs_delta > 0 else 0))
                        else:
                            src_status = "ERROR"
                            err_msg = "Lỗi đồng bộ Zalo."

                    elif src_type == "chatwoot":
                        from app.transport.chatwoot import (
                            provision_and_sync_all_to_chatwoot,
                            pull_recent_conversations_from_chatwoot,
                        )

                        pull_res = pull_recent_conversations_from_chatwoot(
                            s_src,
                            lookback_days=days,
                            max_pages=5,
                            chatwoot_client=chatwoot_client,
                        )
                        push_res = provision_and_sync_all_to_chatwoot(
                            s_src,
                            chatwoot_client=chatwoot_client,
                        )
                        if pull_res.get("ok") or push_res.get("ok"):
                            convs_delta = int(pull_res.get("conversations_imported") or 0) + int(
                                push_res.get("conversations_synced") or 0
                            )
                            msgs_delta = int(pull_res.get("messages_imported") or 0)
                        else:
                            src_status = "ERROR"
                            err_msg = "Lỗi đồng bộ Chatwoot."

                    elif src_type == "personal_messenger":
                        from app.core.worker import worker_manager

                        acc_id = str(extra["account_id"])
                        with worker_manager.orchestrator._group_rr_lock:
                            worker_manager.orchestrator._messenger_last_polled_mono[acc_id] = 0.0
                        convs_delta = 1

                    if src_type in ("meta_page", "pancake_chat", "zalo_personal", "zalo_ctdozlite") and (
                        res.get("partial_read") or res.get("skipped_offline")
                    ):
                        src_status = "ERROR"
                        err_msg = "Chưa đọc hết dữ liệu. Kiểm tra kết nối và đồng bộ lại."
                    self._upsert_checkpoint(
                        s_src,
                        checkpoint_id=cp_id,
                        source_type=src_type,
                        target_id=str(extra.get("connection_id") or extra.get("account_id") or "default"),
                        status=src_status,
                        lookback_days=days,
                        initial_7d_done=(src_status == "SYNCED"),
                        last_cursor=cursor_out,
                        cutoff_since_utc=cutoff_dt,
                        convs_delta=convs_delta,
                        msgs_delta=msgs_delta,
                        last_error=err_msg,
                    )
            except Exception as exc:
                src_status = "ERROR"
                err_msg = type(exc).__name__

            if err_msg:
                errors.append(f"{label}: {err_msg}")
            src_row = {
                "id": cp_id,
                "source_type": src_type,
                "label": label,
                "status": src_status,
                "conversations_synced": convs_delta,
                "messages_synced": msgs_delta,
                "error": err_msg,
            }
            source_results.append(src_row)

            with self._lock:
                self._completed_sources += 1
                self._conversations_synced += convs_delta
                self._messages_synced += msgs_delta
                self._sources_snapshot = list(source_results)
            self._emit_sync_event("sync_progress")

        with self._lock:
            self._running = False
            self._finished_at = utcnow().isoformat()
            self._last_error = errors[0] if errors else None
            self._phase = "PARTIAL_ERROR" if errors else "SYNCED"
        self._emit_sync_event("sync_completed")

        return {
            "ok": len(errors) == 0,
            "lookback_days": days,
            "total_sources": len(tasks_list),
            "completed_sources": len(source_results),
            "conversations_synced": sum(r["conversations_synced"] for r in source_results),
            "messages_synced": sum(r["messages_synced"] for r in source_results),
            "sources": source_results,
            "errors": errors,
        }

    def start_background_7d_sync(self, *, force: bool = False) -> bool:
        """Launch non-blocking 7-day history sync in background on startup or manual re-sync."""
        if settings.offline_test_mode:
            return False
        if not force and not settings.auto_sync_on_startup:
            return False
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()

            def _runner() -> None:
                try:
                    self.run_7d_sync_once(db_mod.SessionLocal)
                except Exception:
                    pass

            t = threading.Thread(target=_runner, name="citilap-startup-7d-sync", daemon=True)
            self._thread = t
            t.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def status(self, db: Session | None = None) -> dict[str, Any]:
        with self._lock:
            snap = {
                "running": self._running,
                "phase": self._phase,
                "lookback_days": int(settings.sync_history_lookback_days),
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "total_sources": self._total_sources,
                "completed_sources": self._completed_sources,
                "conversations_synced": self._conversations_synced,
                "messages_synced": self._messages_synced,
                "last_error": self._last_error,
                "sources": list(self._sources_snapshot),
            }
        if db is not None:
            try:
                if inspect(db.connection()).has_table(SyncCheckpoint.__tablename__):
                    rows = (
                        db.query(SyncCheckpoint)
                        .order_by(SyncCheckpoint.updated_at.desc())
                        .limit(50)
                        .all()
                    )
                    snap["checkpoints"] = [
                        {
                            "id": r.id,
                            "source_type": r.source_type,
                            "target_id": r.target_id,
                            "status": r.status,
                            "lookback_days": r.lookback_days,
                            "initial_7d_done": bool(r.initial_7d_done),
                            "last_synced_at": r.last_synced_at.isoformat() if r.last_synced_at else None,
                            "conversations_synced": int(r.conversations_synced or 0),
                            "messages_synced": int(r.messages_synced or 0),
                            "last_error": r.last_error,
                        }
                        for r in rows
                    ]
            except Exception:
                snap["checkpoints"] = []
        return snap


sync_coordinator = UnifiedSyncCoordinator()
