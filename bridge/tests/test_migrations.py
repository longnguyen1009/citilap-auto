"""
IMP-07b Migration & Schema Verification Suite:
- Real Alembic runs on isolated temporary SQLite files (upgrade 0001 -> seed -> upgrade head -> downgrade -> upgrade).
- Proves env.py respects passed connection/config and never touches operational settings.database_url.
- Verifies PostgreSQL `bridge` schema/FK/alembic_version via native Alembic SQL compile and opt-in
  dedicated `citilap_test_*` PostgreSQL execution (explicitly skipped as Needs-validation when unavailable).
"""
from __future__ import annotations

import io
import json
import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.kpi import summarize_ai_token_usage
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    Base,
    ChannelType,
    Conversation,
    FacebookGroup,
    GroupMode,
    HandoffState,
    MessengerMode,
    SyncState,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import init_db, make_engine

BRIDGE_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BRIDGE_DIR / "alembic.ini"
MIGRATIONS_DIR = BRIDGE_DIR / "migrations"

EXPECTED_BASELINE_TABLES = {
    "accounts",
    "account_locks",
    "system_flags",
    "groups",
    "authors",
    "discovered_posts",
    "publish_plans",
    "conversations",
    "tasks",
    "outbound_dispatches",
    "messages",
    "templates",
    "audit_logs",
}

_NEEDS_PG_MIG_MSG = (
    "PostgreSQL migration suite skipped (Needs-validation on PostgreSQL: "
    "set CITILAP_RUN_POSTGRES_TESTS=1 and CITILAP_TEST_POSTGRES_URL targeting citilap_test_*)."
)


def _make_alembic_config(
    db_url: str | None = None,
    *,
    output_buffer: io.StringIO | None = None,
) -> Config:
    cfg = Config(str(ALEMBIC_INI), output_buffer=output_buffer)
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    if db_url is not None:
        cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _validated_postgres_test_url() -> str:
    if os.environ.get("CITILAP_RUN_POSTGRES_TESTS") != "1":
        pytest.skip(_NEEDS_PG_MIG_MSG)
    raw_url = os.environ.get("CITILAP_TEST_POSTGRES_URL", "").strip()
    if not raw_url:
        pytest.skip(_NEEDS_PG_MIG_MSG)
    try:
        parsed = make_url(raw_url)
    except Exception:
        pytest.fail("Invalid CITILAP_TEST_POSTGRES_URL format.")
    if not parsed.drivername.startswith("postgresql"):
        pytest.fail("CITILAP_TEST_POSTGRES_URL must use a PostgreSQL dialect, never SQLite.")
    db_name = (parsed.database or "").strip()
    if not db_name.startswith("citilap_test_"):
        pytest.fail("CITILAP_TEST_POSTGRES_URL database name must start with 'citilap_test_'.")
    return raw_url


def test_alembic_sqlite_upgrade_data_preservation_nullability_and_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel_db = tmp_path / "must_not_be_touched_operational.sqlite"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{sentinel_db}")

    db_file = tmp_path / "alembic_imp07b.sqlite"
    db_url = f"sqlite:///{db_file}"

    # 1. Upgrade to frozen 0001 baseline via isolated sqlalchemy.url
    command.upgrade(_make_alembic_config(db_url), "0001_baseline_schema")
    assert not sentinel_db.exists()

    eng = make_engine(db_url)
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        insp = inspect(eng)
        assert EXPECTED_BASELINE_TABLES.issubset(set(insp.get_table_names()))
        assert insp.has_table("alembic_version")
        cols_0001 = {c["name"]: c for c in insp.get_columns("audit_logs")}
        assert cols_0001["tokens_in"]["nullable"] is False
        assert cols_0001["tokens_out"]["nullable"] is False

        # Verify key FK constraints are present on baseline 0001
        assert any(fk["referred_table"] == "accounts" for fk in insp.get_foreign_keys("account_locks"))
        assert any(fk["referred_table"] == "tasks" for fk in insp.get_foreign_keys("outbound_dispatches"))
        assert any(fk["referred_table"] == "conversations" for fk in insp.get_foreign_keys("messages"))

        # Baseline 0001 rejects NULL tokens_in/tokens_out
        with SessionFactory() as sess:
            sess.add(
                AuditLog(
                    actor="test",
                    action="WORKFLOW_COMMENT",
                    result="FAILED",
                    tokens_in=None,
                    tokens_out=None,
                    latency_ms=5,
                    created_at=utcnow(),
                )
            )
            with pytest.raises(IntegrityError):
                sess.commit()
            sess.rollback()

        # 2. Insert operational + AI rows at baseline 0001
        now = utcnow()
        with SessionFactory() as sess:
            sess.add(SystemFlag(key="STOP_ALL", value="FALSE", updated_at=now))
            sess.add(
                Account(
                    id="acc_mig_1",
                    name="Migration Sale 1",
                    persona_id="sale_1",
                    channel_type=ChannelType.PERSONAL.value,
                    chatwoot_inbox_id=501,
                    group_mode=GroupMode.SHADOW.value,
                    messenger_mode=MessengerMode.HUMAN_ONLY.value,
                    stop_flag=False,
                    status=AccountStatus.ACTIVE.value,
                    created_at=now,
                )
            )
            sess.flush()
            sess.add(
                FacebookGroup(
                    id="grp_mig_1",
                    fb_group_id="fb_grp_mig_1",
                    name="Migration Group",
                    allow_comment=True,
                    allow_post=True,
                    assigned_account_id="acc_mig_1",
                    created_at=now,
                )
            )
            sess.add(
                Conversation(
                    id="conv_mig_1",
                    channel_type=ChannelType.PERSONAL.value,
                    account_id="acc_mig_1",
                    external_thread_id="th_mig_1",
                    handoff_state=HandoffState.HUMAN_ACTIVE.value,
                    sync_state=SyncState.READY.value,
                    created_at=now,
                )
            )
            sess.flush()
            sess.add(
                Task(
                    id="tsk_mig_1",
                    account_id="acc_mig_1",
                    conversation_id="conv_mig_1",
                    origin=TaskOrigin.HUMAN.value,
                    type=TaskType.MESSENGER_SEND.value,
                    idempotency_key="mig:conv_mig_1:1",
                    status=TaskStatus.PENDING.value,
                    created_at=now,
                )
            )
            sess.add_all(
                [
                    # Non-AI operational row (must stay untouched by 0002 backfill)
                    AuditLog(
                        actor="admin_ui",
                        action="SET_STOP_ALL",
                        result="FALSE",
                        details_json=None,
                        tokens_in=0,
                        tokens_out=0,
                        latency_ms=1,
                        created_at=now,
                    ),
                    # Known billable AI usage (must be preserved)
                    AuditLog(
                        actor="ai_orchestrator",
                        action="WORKFLOW_COMMENT",
                        account_id="acc_mig_1",
                        workflow_run_id="wfr_known",
                        result="SUCCEEDED",
                        details_json=json.dumps(
                            {
                                "usage_status": "known",
                                "usage_complete": True,
                                "tokens_in": 320,
                                "tokens_out": 85,
                                "known_tokens_in": 320,
                                "known_tokens_out": 85,
                            }
                        ),
                        tokens_in=320,
                        tokens_out=85,
                        latency_ms=400,
                        created_at=now,
                    ),
                    # Incomplete fallback usage with partial known tokens (columns -> NULL, details kept)
                    AuditLog(
                        actor="ai_orchestrator",
                        action="WORKFLOW_COMMENT",
                        account_id="acc_mig_1",
                        workflow_run_id="wfr_partial",
                        result="SUCCEEDED",
                        details_json=json.dumps(
                            {
                                "usage_status": "unknown",
                                "usage_complete": False,
                                "tokens_in": None,
                                "tokens_out": None,
                                "known_tokens_in": 210,
                                "known_tokens_out": 65,
                                "missing_usage_attempts": 1,
                            }
                        ),
                        tokens_in=210,
                        tokens_out=65,
                        latency_ms=550,
                        created_at=now,
                    ),
                    # Explicit non-billable heuristic row (keeps 0/0)
                    AuditLog(
                        actor="ai_orchestrator",
                        action="WORKFLOW_COMMENT",
                        account_id="acc_mig_1",
                        workflow_run_id="wfr_offline",
                        result="SUCCEEDED",
                        details_json=json.dumps(
                            {
                                "usage_status": "non_billable",
                                "usage_complete": True,
                                "billable": False,
                                "offline": True,
                                "tokens_in": 0,
                                "tokens_out": 0,
                                "known_tokens_in": 0,
                                "known_tokens_out": 0,
                            }
                        ),
                        tokens_in=0,
                        tokens_out=0,
                        latency_ms=5,
                        created_at=now,
                    ),
                    # Legacy WORKFLOW row missing details_json with fabricated 800/150 -> MUST become NULL
                    AuditLog(
                        actor="ai_orchestrator",
                        action="WORKFLOW_COMMENT",
                        account_id="acc_mig_1",
                        workflow_run_id="wfr_legacy_null",
                        result="SUCCEEDED",
                        details_json=None,
                        tokens_in=800,
                        tokens_out=150,
                        latency_ms=300,
                        created_at=now,
                    ),
                    # Legacy WORKFLOW row with malformed JSON & fabricated 1500/300 -> MUST become NULL
                    AuditLog(
                        actor="ai_orchestrator",
                        action="WORKFLOW_COMMENT",
                        account_id="acc_mig_1",
                        workflow_run_id="wfr_legacy_malformed",
                        result="SUCCEEDED",
                        details_json="{not-valid-json",
                        tokens_in=1500,
                        tokens_out=300,
                        latency_ms=350,
                        created_at=now,
                    ),
                    # Legacy WORKFLOW row with JSON dict missing usage_status -> MUST become NULL
                    AuditLog(
                        actor="ai_orchestrator",
                        action="WORKFLOW_CLASSIFY",
                        account_id="acc_mig_1",
                        workflow_run_id="wfr_legacy_no_status",
                        result="SUCCEEDED",
                        details_json=json.dumps({"model": "gpt-4o-mini"}),
                        tokens_in=0,
                        tokens_out=0,
                        latency_ms=200,
                        created_at=now,
                    ),
                ]
            )
            sess.commit()

        # 3. Upgrade to head using an explicit passed connection (env.py must honor it)
        cfg_conn = _make_alembic_config()
        with eng.begin() as conn:
            cfg_conn.attributes["connection"] = conn
            command.upgrade(cfg_conn, "head")
        assert not sentinel_db.exists()

        insp_head = inspect(eng)
        for table in ("messages", "tasks"):
            indexes = {i["name"]: i["column_names"] for i in insp_head.get_indexes(table)}
            assert indexes[f"ix_{table}_thread_time"] == ["conversation_id", "created_at", "id"]
        scope_ix = {i["name"]: i["column_names"] for i in insp_head.get_indexes("inbox_send_requests")}
        assert scope_ix["ix_inbox_send_requests_scope"] == ["user_id", "account_id", "conversation_id"]
        cols_0002 = {c["name"]: c for c in insp_head.get_columns("audit_logs")}
        assert cols_0002["tokens_in"]["nullable"] is True
        assert cols_0002["tokens_out"]["nullable"] is True

        with SessionFactory() as sess:
            assert (
                sess.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0022_ai_agent_decisions_index"
            )
            for aux_tbl in (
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
                "media_folders",
                "media_assets",
                "quick_reply_shortcuts",
                "conversation_tag_assignments",
                "conversation_internal_notes",
                "customer_phone_identities",
                "customer_identity_links",
                "inbox_phone_lookups",
                "inbox_lookup_quotas",
                "inbox_send_requests",
                "post_purchase_care_schedules",
                "sale_qa_audit_reports",
                "sync_checkpoints",
            ):
                assert insp_head.has_table(aux_tbl)
            assert set(Base.metadata.tables.keys()).issubset(set(insp_head.get_table_names()))
            assert sess.get(Account, "acc_mig_1") is not None
            assert sess.get(FacebookGroup, "grp_mig_1") is not None
            assert sess.get(Task, "tsk_mig_1") is not None
            assert is_stop_all_enabled(sess) is False

            by_run = {
                (row.workflow_run_id or row.action): row
                for row in sess.query(AuditLog).order_by(AuditLog.id).all()
            }
            assert len(by_run) == 7
            # Non-AI untouched
            assert by_run["SET_STOP_ALL"].tokens_in == 0 and by_run["SET_STOP_ALL"].tokens_out == 0
            # Known preserved
            assert by_run["wfr_known"].tokens_in == 320 and by_run["wfr_known"].tokens_out == 85
            # Partial unknown -> NULL columns, partial known preserved in details_json
            assert by_run["wfr_partial"].tokens_in is None and by_run["wfr_partial"].tokens_out is None
            partial_details = json.loads(by_run["wfr_partial"].details_json or "{}")
            assert partial_details["usage_status"] == "unknown"
            assert partial_details["known_tokens_in"] == 210
            assert partial_details["known_tokens_out"] == 65
            # Explicit non-billable -> 0/0
            assert by_run["wfr_offline"].tokens_in == 0 and by_run["wfr_offline"].tokens_out == 0
            # Legacy missing/malformed/no-status -> NULL (never promoted to known)
            for run_key in ("wfr_legacy_null", "wfr_legacy_malformed", "wfr_legacy_no_status"):
                assert by_run[run_key].tokens_in is None
                assert by_run[run_key].tokens_out is None

            usage_sum = summarize_ai_token_usage(sess.query(AuditLog).all())
            assert usage_sum.known_usage_count == 1
            assert usage_sum.non_billable_count == 1
            assert usage_sum.missing_usage_count == 4
            assert usage_sum.tokens_in_known == 530
            assert usage_sum.tokens_out_known == 150
            assert usage_sum.usage_complete is False

        # Idempotent init_db must NOT overwrite STOP_ALL='FALSE'
        init_db(eng)
        with SessionFactory() as sess:
            assert is_stop_all_enabled(sess) is False

        # 4. Data-safe downgrade to 0001 preserves all rows and keeps unknown details unknown
        cfg_down = _make_alembic_config()
        with eng.begin() as conn:
            cfg_down.attributes["connection"] = conn
            command.downgrade(cfg_down, "0001_baseline_schema")

        cols_down = {c["name"]: c for c in inspect(eng).get_columns("audit_logs")}
        assert cols_down["tokens_in"]["nullable"] is False
        assert cols_down["tokens_out"]["nullable"] is False

        with SessionFactory() as sess:
            assert sess.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0001_baseline_schema"
            down_rows = sess.query(AuditLog).all()
            assert len(down_rows) == 7
            down_sum = summarize_ai_token_usage(down_rows)
            assert down_sum.known_usage_count == 1
            assert down_sum.missing_usage_count == 4
            assert down_sum.usage_complete is False

        # 5. Re-upgrade to head restores NULL on unknown/legacy rows without losing known usage
        cfg_reup = _make_alembic_config()
        with eng.begin() as conn:
            cfg_reup.attributes["connection"] = conn
            command.upgrade(cfg_reup, "head")

        with SessionFactory() as sess:
            reup_by_run = {
                (row.workflow_run_id or row.action): row
                for row in sess.query(AuditLog).all()
            }
            assert reup_by_run["wfr_known"].tokens_in == 320 and reup_by_run["wfr_known"].tokens_out == 85
            assert reup_by_run["wfr_offline"].tokens_in == 0 and reup_by_run["wfr_offline"].tokens_out == 0
            for run_key in ("wfr_partial", "wfr_legacy_null", "wfr_legacy_malformed", "wfr_legacy_no_status"):
                assert reup_by_run[run_key].tokens_in is None
                assert reup_by_run[run_key].tokens_out is None
    finally:
        eng.dispose()


def test_postgres_schema_bridge_native_compile_and_engine_options() -> None:
    pg_url = "postgresql+psycopg://br:compile_only@127.0.0.1:5432/citilap_compile_only"
    pg_eng = make_engine(pg_url)
    sqlite_eng = make_engine("sqlite:///:memory:")
    try:
        assert pg_eng.get_execution_options().get("schema_translate_map") == {None: "bridge"}
        assert "schema_translate_map" not in sqlite_eng.get_execution_options()
    finally:
        pg_eng.dispose()
        sqlite_eng.dispose()

    up_buf = io.StringIO()
    command.upgrade(_make_alembic_config(pg_url, output_buffer=up_buf), "head", sql=True)
    up_sql = up_buf.getvalue()
    assert 'CREATE SCHEMA IF NOT EXISTS "bridge"' in up_sql
    assert 'SET LOCAL search_path TO "bridge"' in up_sql
    assert "CREATE TABLE bridge.alembic_version" in up_sql
    assert "INSERT INTO bridge.alembic_version" in up_sql
    assert "CREATE TABLE accounts" in up_sql
    assert "FOREIGN KEY(account_id) REFERENCES accounts (id) ON DELETE CASCADE" in up_sql
    assert "FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE SET NULL" in up_sql
    assert "CONSTRAINT uq_conv_thread UNIQUE" in up_sql
    assert "ALTER TABLE audit_logs ALTER COLUMN tokens_in DROP NOT NULL" in up_sql
    assert "ALTER TABLE audit_logs ALTER COLUMN tokens_out DROP NOT NULL" in up_sql
    assert "CREATE TABLE inbound_message_batches" in up_sql
    assert "CREATE TABLE automation_circuit_windows" in up_sql
    assert "CREATE TABLE conversation_sla_states" in up_sql
    assert "CREATE TABLE deal_pipeline_items" in up_sql
    assert "CREATE TABLE deal_pipeline_activities" in up_sql
    assert "CREATE TABLE customer_profiles" in up_sql
    assert "CREATE TABLE external_connections" in up_sql
    assert "CREATE TABLE media_folders" in up_sql
    assert "CREATE TABLE quick_reply_shortcuts" in up_sql
    assert "CREATE TABLE customer_phone_identities" in up_sql
    assert "CREATE TABLE customer_identity_links" in up_sql
    assert "CREATE TABLE post_purchase_care_schedules" in up_sql
    assert "CREATE TABLE sale_qa_audit_reports" in up_sql
    assert "ix_ai_agent_decisions_status_account_target" in up_sql

    down_buf = io.StringIO()
    command.downgrade(
        _make_alembic_config(pg_url, output_buffer=down_buf),
        "0002_ai_usage_nullable:0001_baseline_schema",
        sql=True,
    )
    down_sql = down_buf.getvalue()
    assert 'SET LOCAL search_path TO "bridge"' in down_sql
    assert "UPDATE audit_logs" in down_sql
    assert "tokens_in IS NULL" in down_sql
    assert "ALTER TABLE audit_logs ALTER COLUMN tokens_in SET NOT NULL" in down_sql
    assert "ALTER TABLE audit_logs ALTER COLUMN tokens_out SET NOT NULL" in down_sql
    assert "UPDATE bridge.alembic_version" in down_sql


def test_pg_migrations_isolated_schema_opt_in() -> None:
    pg_url = _validated_postgres_test_url()
    schema_name = f"citilap_migtest_{uuid.uuid4().hex[:12]}"

    admin_engine = create_engine(
        pg_url,
        future=True,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError:
        admin_engine.dispose()
        pytest.skip("PostgreSQL test server unreachable (Needs-validation on PostgreSQL).")

    mig_engine = make_engine(pg_url, schema=schema_name)
    try:
        with mig_engine.begin() as conn:
            cfg_0001 = _make_alembic_config()
            cfg_0001.attributes["connection"] = conn
            cfg_0001.attributes["target_schema"] = schema_name
            command.upgrade(cfg_0001, "0001_baseline_schema")

        insp_0001 = inspect(mig_engine)
        assert insp_0001.has_table("alembic_version", schema=schema_name)
        assert EXPECTED_BASELINE_TABLES.issubset(set(insp_0001.get_table_names(schema=schema_name)))
        fks = insp_0001.get_foreign_keys("account_locks", schema=schema_name)
        assert any(
            fk["referred_table"] == "accounts" and fk.get("referred_schema") in (schema_name, None)
            for fk in fks
        )

        SessionFactory = sessionmaker(bind=mig_engine, autoflush=False, autocommit=False, expire_on_commit=False)
        with SessionFactory() as sess:
            sess.add(
                AuditLog(
                    actor="ai_orchestrator",
                    action="WORKFLOW_COMMENT",
                    workflow_run_id="pg_legacy",
                    result="SUCCEEDED",
                    details_json=None,
                    tokens_in=800,
                    tokens_out=150,
                    latency_ms=10,
                    created_at=utcnow(),
                )
            )
            sess.commit()

        with mig_engine.begin() as conn:
            cfg_head = _make_alembic_config()
            cfg_head.attributes["connection"] = conn
            cfg_head.attributes["target_schema"] = schema_name
            command.upgrade(cfg_head, "head")

        cols_pg = {c["name"]: c for c in inspect(mig_engine).get_columns("audit_logs", schema=schema_name)}
        assert cols_pg["tokens_in"]["nullable"] is True
        assert cols_pg["tokens_out"]["nullable"] is True

        pg_tables_head = set(inspect(mig_engine).get_table_names(schema=schema_name)) - {"alembic_version"}
        assert pg_tables_head == set(Base.metadata.tables.keys())

        with SessionFactory() as sess:
            assert (
                sess.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0022_ai_agent_decisions_index"
            )
            row = sess.query(AuditLog).filter(AuditLog.workflow_run_id == "pg_legacy").one()
            assert row.tokens_in is None and row.tokens_out is None

        # Downgrade 0004 -> 0003 drops only the 5 ChatbotX tables and preserves 0003 + baseline
        with mig_engine.begin() as conn:
            cfg_0003 = _make_alembic_config()
            cfg_0003.attributes["connection"] = conn
            cfg_0003.attributes["target_schema"] = schema_name
            command.downgrade(cfg_0003, "0003_autosale_auxiliary_tables")

        pg_tables_0003 = set(inspect(mig_engine).get_table_names(schema=schema_name))
        assert "automation_job_states" in pg_tables_0003
        assert "accounts" in pg_tables_0003
        assert "deal_pipeline_items" not in pg_tables_0003
        assert "deal_pipeline_activities" not in pg_tables_0003

        with mig_engine.begin() as conn:
            cfg_rehead = _make_alembic_config()
            cfg_rehead.attributes["connection"] = conn
            cfg_rehead.attributes["target_schema"] = schema_name
            command.upgrade(cfg_rehead, "head")

        assert (
            set(inspect(mig_engine).get_table_names(schema=schema_name)) - {"alembic_version"}
            == set(Base.metadata.tables.keys())
        )

        # Schema bootstrap + STOP_ALL=TRUE remains idempotent inside target schema
        init_db(mig_engine)
        with SessionFactory() as sess:
            assert is_stop_all_enabled(sess) is True
    finally:
        mig_engine.dispose()
        try:
            with admin_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        finally:
            admin_engine.dispose()
