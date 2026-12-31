"""Offline + opt-in PostgreSQL regression tests for Phase 6: Alembic 0003, Operator CLI, and Inbox Copilot."""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.cli import main as cli_main
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import AutomationJobState, Base, utcnow
from app.core.worker import AUTOMATION_JOB_DIRECTOR, AUTOMATION_JOB_FOLLOWUPS, BackgroundWorkerManager
from app.db import init_db, make_engine
from app.supervisor import supervisor

BRIDGE_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BRIDGE_DIR / "alembic.ini"
MIGRATIONS_DIR = BRIDGE_DIR / "migrations"


def _alembic_cfg(db_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_alembic_0003_idempotent_on_preexisting_create_all_tables_and_roundtrip(tmp_path: Path) -> None:
    """
    Upgrading to 0003 succeeds both on fresh 0002 DBs AND on DBs where `init_db()` (`create_all`)
    already created the auxiliary tables prior to formal Alembic upgrade.
    """
    db_file = tmp_path / "r6_idempotent_0003.sqlite"
    db_url = f"sqlite:///{db_file}"
    cfg = _alembic_cfg(db_url)

    command.upgrade(cfg, "0002_ai_usage_nullable")
    eng = make_engine(db_url)
    try:
        # Simulate existing deployment that ran init_db() before Alembic 0003 existed
        init_db(target_engine=eng)
        assert inspect(eng).has_table("automation_job_states")
        assert inspect(eng).has_table("task_schedules")

        # Upgrading to head must succeed idempotently without TableAlreadyExists error
        command.upgrade(cfg, "head")
        with eng.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == "0022_ai_agent_decisions_index"

        # Downgrade head -> 0002 drops auxiliary tables cleanly, then re-upgrade recreates them
        command.downgrade(cfg, "0002_ai_usage_nullable")
        insp_down = inspect(eng)
        assert not insp_down.has_table("automation_job_states")
        assert not insp_down.has_table("task_schedules")
        assert not insp_down.has_table("deal_pipeline_items")
        assert not insp_down.has_table("deal_pipeline_activities")
        assert not insp_down.has_table("customer_profiles")
        assert not insp_down.has_table("external_connections")
        assert not insp_down.has_table("customer_identity_links")
        for tbl in ("inbox_phone_lookups", "inbox_lookup_quotas", "inbox_send_requests"):
            assert not insp_down.has_table(tbl)
        assert insp_down.has_table("accounts")

        command.upgrade(cfg, "head")
        insp_up = inspect(eng)
        for tbl in (
            "followup_schedules",
            "kb_examples",
            "account_schedules",
            "attribution_codes",
            "ai_agent_decisions",
            "task_schedules",
            "attribution_mentions",
            "attribution_won_orders",
            "automation_job_states",
            "inbound_message_batches",
            "automation_circuit_windows",
            "conversation_sla_states",
            "deal_pipeline_items",
            "deal_pipeline_activities",
            "customer_profiles",
            "external_connections",
            "customer_identity_links",
            "inbox_phone_lookups",
            "inbox_lookup_quotas",
            "inbox_send_requests",
        ):
            assert insp_up.has_table(tbl)
    finally:
        eng.dispose()


def test_r9_alembic_0004_full_metadata_parity_fks_indexes_unique_and_downgrade_0003(
    tmp_path: Path,
) -> None:
    """
    R9 regression:
    - Fresh SQLite `0002 -> head` creates 100% of `Base.metadata.tables` without relying on `create_all`.
    - Verifies columns, nullability, FKs (`ondelete`), indexes, and unique constraint on the 5 tables of `0004`.
    - `downgrade 0004 -> 0003` drops only the 5 tables of `0004`, preserving baseline and `0003` tables + rows,
      and re-upgrade to `head` restores all 5 tables.
    - Revision `0004_chatbotx_tables` uses static schema definitions and never leaks future `Base.metadata` tables.
    """
    from importlib import import_module
    from sqlalchemy import Column, Integer, Table
    from sqlalchemy.exc import IntegrityError
    from app.core.models import (
        Account,
        ChannelType,
        Conversation,
        DealPipelineActivity,
        DealPipelineItem,
    )

    db_file = tmp_path / "r9_fresh_0004.sqlite"
    db_url = f"sqlite:///{db_file}"
    cfg = _alembic_cfg(db_url)

    # 1. Upgrade fresh SQLite through 0002 -> head without init_db/create_all
    command.upgrade(cfg, "0002_ai_usage_nullable")
    command.upgrade(cfg, "head")

    eng = make_engine(db_url)
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        insp = inspect(eng)
        migrated_tables = set(insp.get_table_names()) - {"alembic_version"}
        expected_tables = set(Base.metadata.tables.keys())
        assert migrated_tables == expected_tables

        with eng.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == "0022_ai_agent_decisions_index"
            assert insp.get_pk_constraint("hunt_progress")["constrained_columns"] == ["account_id", "group_id"]
            assert {fk["referred_table"] for fk in insp.get_foreign_keys("hunt_progress")} == {"accounts", "groups"}
            assert len(ver) <= 32

        # 2. Check FKs, indexes, and unique constraints on the 5 tables
        expected_indexes = {
            "inbound_message_batches": {
                "ix_inbound_message_batches_account_id",
                "ix_inbound_message_batches_due_at",
                "ix_inbound_message_batches_status",
            },
            "automation_circuit_windows": {
                "ix_automation_circuit_windows_rule_key",
                "ix_automation_circuit_windows_contact_key",
            },
            "conversation_sla_states": {
                "ix_conversation_sla_states_account_id",
                "ix_conversation_sla_states_response_due_at",
            },
            "deal_pipeline_items": {
                "ix_deal_pipeline_items_conversation_id",
                "ix_deal_pipeline_items_discovered_post_id",
                "ix_deal_pipeline_items_account_id",
                "ix_deal_pipeline_items_stage_key",
            },
            "deal_pipeline_activities": {
                "ix_deal_pipeline_activities_deal_id",
            },
        }
        for tbl_name, exp_ix_names in expected_indexes.items():
            actual_ix_names = {ix["name"] for ix in insp.get_indexes(tbl_name)}
            assert exp_ix_names.issubset(actual_ix_names), f"Missing index on {tbl_name}: {exp_ix_names - actual_ix_names}"

        fks_imb = insp.get_foreign_keys("inbound_message_batches")
        assert any(
            fk["referred_table"] == "conversations"
            and fk.get("options", {}).get("ondelete", "").upper() == "CASCADE"
            for fk in fks_imb
        )
        fks_sla = insp.get_foreign_keys("conversation_sla_states")
        assert any(
            fk["referred_table"] == "conversations"
            and fk.get("options", {}).get("ondelete", "").upper() == "CASCADE"
            for fk in fks_sla
        )
        fks_deal = insp.get_foreign_keys("deal_pipeline_items")
        assert any(
            fk["referred_table"] == "conversations"
            and fk.get("options", {}).get("ondelete", "").upper() == "SET NULL"
            for fk in fks_deal
        )
        assert any(
            fk["referred_table"] == "discovered_posts"
            and fk.get("options", {}).get("ondelete", "").upper() == "SET NULL"
            for fk in fks_deal
        )
        fks_act = insp.get_foreign_keys("deal_pipeline_activities")
        assert any(
            fk["referred_table"] == "deal_pipeline_items"
            and fk.get("options", {}).get("ondelete", "").upper() == "CASCADE"
            for fk in fks_act
        )

        uqs_deal = insp.get_unique_constraints("deal_pipeline_items")
        assert any("idempotency_key" in (uq.get("column_names") or []) for uq in uqs_deal)

        # Runtime check: unique constraint & FK cascade on 0004 tables, plus seed baseline + 0003 data
        now = utcnow()
        with SessionFactory() as s:
            s.add(Account(id="acc_r9", name="Sale R9", channel_type=ChannelType.PERSONAL.value, created_at=now))
            s.flush()
            s.add(
                Conversation(
                    id="conv_r9",
                    channel_type=ChannelType.PERSONAL.value,
                    account_id="acc_r9",
                    external_thread_id="th_r9",
                    created_at=now,
                )
            )
            s.add(
                AutomationJobState(
                    job_name="due_followups",
                    status="IDLE",
                    updated_at=now,
                )
            )
            s.add(
                DealPipelineItem(
                    id="deal_r9_1",
                    conversation_id="conv_r9",
                    account_id="acc_r9",
                    customer_name="Khách R9",
                    stage_key="NEW_LEAD",
                    idempotency_key="idem:r9:1",
                    stage_entered_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            s.flush()
            s.add(
                DealPipelineActivity(
                    id="act_r9_1",
                    deal_id="deal_r9_1",
                    actor="owner_ui",
                    action="CREATED",
                    created_at=now,
                )
            )
            s.commit()

            # Duplicate idempotency_key on deal_pipeline_items must raise IntegrityError
            s.add(
                DealPipelineItem(
                    id="deal_r9_dup",
                    account_id="acc_r9",
                    customer_name="Khách R9 Dup",
                    stage_key="NEW_LEAD",
                    idempotency_key="idem:r9:1",
                    stage_entered_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                s.commit()
            s.rollback()

        # 3. Downgrade 0004 -> 0003 drops only 0004 tables and keeps baseline + 0003 data intact
        command.downgrade(cfg, "0003_autosale_auxiliary_tables")
        insp_0003 = inspect(eng)
        for tbl_0004 in (
            "inbound_message_batches",
            "automation_circuit_windows",
            "conversation_sla_states",
            "deal_pipeline_items",
            "deal_pipeline_activities",
        ):
            assert not insp_0003.has_table(tbl_0004)
        assert insp_0003.has_table("accounts")
        assert insp_0003.has_table("conversations")
        assert insp_0003.has_table("automation_job_states")
        assert insp_0003.has_table("task_schedules")

        with SessionFactory() as s:
            assert s.get(Account, "acc_r9") is not None
            assert s.get(Conversation, "conv_r9") is not None
            assert s.get(AutomationJobState, "due_followups") is not None

        # 4. Re-upgrade 0003 -> head while future table is registered on Base.metadata (must not leak)
        future_tbl = Table("r9_future_unreleased_table", Base.metadata, Column("id", Integer, primary_key=True))
        try:
            rev_0004 = import_module("migrations.versions.0004_chatbotx_tables")
            assert not hasattr(rev_0004, "Base")
            command.upgrade(cfg, "head")
            insp_reup = inspect(eng)
            assert not insp_reup.has_table(future_tbl.name)
        finally:
            Base.metadata.remove(future_tbl)

        assert set(inspect(eng).get_table_names()) - {"alembic_version"} == set(Base.metadata.tables.keys())
    finally:
        eng.dispose()


def test_cli_automation_status_reconcile_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_file = tmp_path / "r6_cli.sqlite"
    db_url = f"sqlite:///{db_file}"
    eng = make_engine(db_url)
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)

    try:
        with SessionFactory() as s:
            s.add(
                AutomationJobState(
                    job_name=AUTOMATION_JOB_DIRECTOR,
                    status="UNCERTAIN",
                    run_token="run_cli_123",
                    last_error="RuntimeError: cli test",
                    updated_at=utcnow(),
                )
            )
            s.commit()

        # 1. automation-status returns JSON with both jobs
        rc = cli_main(["automation-status", "--database-url", db_url])
        assert rc == 0
        st_out = json.loads(capsys.readouterr().out)
        assert st_out["ok"] is True
        assert st_out["stop_all"] is True
        jobs = {j["job_name"]: j for j in st_out["jobs"]}
        assert jobs[AUTOMATION_JOB_DIRECTOR]["status"] == "UNCERTAIN"
        assert jobs[AUTOMATION_JOB_DIRECTOR]["run_token"] == "run_cli_123"

        # 2. reconcile-automation without --ack fails cleanly (exit 1)
        rc_no_ack = cli_main(
            [
                "reconcile-automation",
                "--job",
                AUTOMATION_JOB_DIRECTOR,
                "--expected-run-token",
                "run_cli_123",
                "--database-url",
                db_url,
            ]
        )
        assert rc_no_ack == 1
        no_ack_out = json.loads(capsys.readouterr().out)
        assert no_ack_out["error"] == "OWNER_ACKNOWLEDGEMENT_REQUIRED"

        # 3. reconcile-automation with --ack + exact token (job OFF & STOP_ALL ON) succeeds
        rc_ok = cli_main(
            [
                "reconcile-automation",
                "--job",
                AUTOMATION_JOB_DIRECTOR,
                "--expected-run-token",
                "run_cli_123",
                "--ack",
                "--database-url",
                db_url,
            ]
        )
        assert rc_ok == 0
        ok_out = json.loads(capsys.readouterr().out)
        assert ok_out["ok"] is True and ok_out["status"] == "IDLE"

        # 4. doctor returns readiness diagnostics cleanly
        rc_doc = cli_main(["doctor", "--database-url", db_url])
        assert rc_doc == 0
        doc_out = json.loads(capsys.readouterr().out)
        assert doc_out["ok"] is True
        assert doc_out["missing_auxiliary_tables"] == []
        assert doc_out["automation_jobs_needing_reconcile"] == []
    finally:
        eng.dispose()


def test_inbox_renders_sale_copilot_quick_drawer_copy_draft_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "r6_inbox.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or test_engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")

    def _override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "r6_secret_token")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            assert (
                client.post(
                    "/login",
                    data={"username": "admin", "password": "r6_secret_token", "next": "/inbox"},
                    follow_redirects=False,
                ).status_code
                == 303
            )
            html = client.get("/inbox").text
            assert 'id="copilot-root"' in html
            assert 'id="copilot-compare-form"' in html
            assert 'id="copilot-installment-form"' in html
            assert 'id="copilot-tradein-form"' in html
            assert 'data-copy-target="#copilot-compare-out"' in html
            assert "Không tự gửi" in html
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_pg_concurrent_automation_tick_only_one_wins_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in PostgreSQL concurrency verification for R3C3 `run_automation_tick` atomic claim."""
    if os.environ.get("CITILAP_RUN_POSTGRES_TESTS") != "1":
        pytest.skip("PostgreSQL concurrency test skipped (set CITILAP_RUN_POSTGRES_TESTS=1).")
    raw_url = os.environ.get("CITILAP_TEST_POSTGRES_URL", "").strip()
    if not raw_url:
        pytest.skip("CITILAP_TEST_POSTGRES_URL not set.")
    parsed = make_url(raw_url)
    if not parsed.drivername.startswith("postgresql") or not (parsed.database or "").startswith("citilap_test_"):
        pytest.fail("CITILAP_TEST_POSTGRES_URL must target a PostgreSQL citilap_test_* database.")

    schema_name = f"citilap_r3c3pg_{uuid.uuid4().hex[:10]}"
    admin_eng = create_engine(raw_url, future=True, pool_pre_ping=True, connect_args={"connect_timeout": 3})
    try:
        with admin_eng.connect() as conn:
            conn.execute(text("SELECT 1"))
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
            conn.commit()
    except OperationalError:
        admin_eng.dispose()
        pytest.skip("PostgreSQL test server unreachable.")

    eng = make_engine(raw_url, schema=schema_name)
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
        with SessionFactory() as s:
            set_stop_all(s, enabled=False, actor="pg_test")

        monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", True)
        monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
        monkeypatch.setattr(settings, "auto_followup_interval_seconds", 300)

        t0 = utcnow()
        barrier = threading.Barrier(2)
        mu = threading.Lock()
        runs = 0
        errs: list[BaseException] = []

        def _exec(_s) -> dict[str, Any]:
            nonlocal runs
            with mu:
                runs += 1
            return {"ok": True, "processed_count": 0}

        def _worker() -> None:
            mgr = BackgroundWorkerManager()
            barrier.wait(timeout=5.0)
            try:
                mgr.run_single_cycle(session_factory=SessionFactory, now=t0, followup_executor=_exec)
            except BaseException as exc:
                with mu:
                    errs.append(exc)

        th1 = threading.Thread(target=_worker)
        th2 = threading.Thread(target=_worker)
        th1.start()
        th2.start()
        th1.join(timeout=15.0)
        th2.join(timeout=15.0)
        assert not th1.is_alive() and not th2.is_alive()
        assert errs == []
        assert runs == 1

        with SessionFactory() as s:
            row = s.get(AutomationJobState, AUTOMATION_JOB_FOLLOWUPS)
            assert row is not None and row.status == "IDLE"
    finally:
        eng.dispose()
        try:
            with admin_eng.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        finally:
            admin_eng.dispose()
