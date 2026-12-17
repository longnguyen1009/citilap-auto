"""
Regression & End-to-End Tests for IMP-01 (Webhook HMAC/Auth + Admin Auth/CSRF),
IMP-02 (Seed Safety + AI_AUTO Allowlist + Group Gate Re-check), IMP-05 (Honest Offline PoC),
and CLI/Fairness using strictly isolated temporary SQLite databases (never operational DB).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

import app.api as api_mod
import app.cli as cli_mod
import app.db as db_mod
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import (
    FairnessScheduler,
    acquire_account_lock,
    authorize_dispatch,
    commit_takeover,
    ensure_stop_all_flag_bootstrapped,
    is_stop_all_enabled,
    lease_next_task,
    set_account_stop_flag,
    set_stop_all,
)
from app.core.models import (
    Account,
    Base,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    PublishPlanStatus,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import make_engine
from app.notify import TelegramNotifier
from app.transport import FacebookGroupPipeline, FakeTransport, MetaPagesPublisher


def _make_basic_auth_header(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _sign_chatwoot_raw(raw_body: bytes, secret: str, ts: str | None = None) -> tuple[str, str]:
    timestamp = ts or str(int(time.time()))
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}", timestamp


def _extract_csrf_token(html_body: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_body)
    assert m is not None, "Expected hidden csrf_token input in Admin UI HTML"
    return m.group(1)


@pytest.fixture()
def isolated_app_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """
    Bind FastAPI app & CLI to a fresh temporary SQLite database per test so tests
    NEVER read or write `bridge/citilap_bridge.db`.
    """
    db_file = tmp_path / "isolated_api_test.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or test_engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")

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
    monkeypatch.setattr(cli_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(cli_mod, "init_db", _init_test_db)

    # Configure isolated test secrets (fail-closed tests override these explicitly)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "test_admin_secret_token_123")
    monkeypatch.setattr(settings, "chatwoot_webhook_secret", "test_webhook_secret_456")
    monkeypatch.setattr(settings, "chatwoot_webhook_auth_mode", "hmac")
    monkeypatch.setattr(settings, "default_shadow_mode", True)

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        yield TestingSessionLocal
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_imp01_webhook_endpoint_auth_raw_bytes_and_no_db_writes_on_reject(
    isolated_app_env, monkeypatch: pytest.MonkeyPatch
):
    SessionFactory = isolated_app_env
    payload_dict = {
        "inbox_type": "PERSONAL_API_CHANNEL",
        "account_id": "acc_sale_1",
        "external_thread_id": "th_imp01_1",
        "external_msg_id": f"m_imp01_{uuid.uuid4().hex[:6]}",
        "message_type": "outgoing",
        "private": False,
        "source_id": None,
        "content_text": "Dạ shop gửi ảnh thật máy Dell nhé",
    }
    # Deliberately non-canonical whitespace to verify signature is computed over EXACT raw bytes
    raw_wire_bytes = (
        '{\n  "inbox_type": "PERSONAL_API_CHANNEL",\n'
        '  "account_id": "acc_sale_1",\n'
        '  "external_thread_id": "th_imp01_1",\n'
        f'  "external_msg_id": "{payload_dict["external_msg_id"]}",\n'
        '  "message_type": "outgoing",\n'
        '  "private": false,\n'
        '  "source_id": null,\n'
        '  "content_text": "Dạ shop gửi ảnh thật máy Dell nhé"\n}'
    ).encode("utf-8")

    with TestClient(api_mod.app) as client:
        # 1. Fail closed (503) when CHATWOOT_WEBHOOK_SECRET is missing -> 0 DB writes
        monkeypatch.setattr(settings, "chatwoot_webhook_secret", "")
        r_no_secret = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={"Content-Type": "application/json"},
        )
        assert r_no_secret.status_code == 503

        # Restore secret for signature rejection checks
        secret = "test_webhook_secret_456"
        monkeypatch.setattr(settings, "chatwoot_webhook_secret", secret)

        # 2. Unsigned payload -> 401
        r_unsigned = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={"Content-Type": "application/json"},
        )
        assert r_unsigned.status_code == 401

        # 3. Invalid signature -> 401
        ts_now = str(int(time.time()))
        r_bad_sig = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Chatwoot-Signature": "sha256=0000deadbeef",
                "X-Chatwoot-Timestamp": ts_now,
            },
        )
        assert r_bad_sig.status_code == 401

        # 4. Signature computed over compact re-serialized JSON instead of exact wire bytes -> MUST REJECT (401)
        compact_bytes = json.dumps(payload_dict, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        assert compact_bytes != raw_wire_bytes
        compact_sig, compact_ts = _sign_chatwoot_raw(compact_bytes, secret)
        r_reserialized = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Chatwoot-Signature": compact_sig,
                "X-Chatwoot-Timestamp": compact_ts,
            },
        )
        assert r_reserialized.status_code == 401

        # 5. Stale timestamp (> 300s) even with matching signature -> 401
        stale_ts = str(int(time.time()) - 600)
        stale_sig, _ = _sign_chatwoot_raw(raw_wire_bytes, secret, ts=stale_ts)
        r_stale = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Chatwoot-Signature": stale_sig,
                "X-Chatwoot-Timestamp": stale_ts,
            },
        )
        assert r_stale.status_code == 401

        # 6. Replay with forged fresh timestamp reusing stale_sig -> 401
        r_forged_ts = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Chatwoot-Signature": stale_sig,
                "X-Chatwoot-Timestamp": ts_now,
            },
        )
        assert r_forged_ts.status_code == 401

        # Verify ZERO rows were written to messages/conversations/tasks across all rejected attempts!
        with SessionFactory() as db:
            assert db.query(Message).count() == 0
            assert db.query(Conversation).count() == 0
            assert db.query(Task).count() == 0

        # 7. Valid raw-bytes HMAC signature -> 200 and persists cleanly
        good_sig, good_ts = _sign_chatwoot_raw(raw_wire_bytes, secret)
        r_ok = client.post(
            "/api/webhooks/chatwoot",
            content=raw_wire_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Chatwoot-Signature": good_sig,
                "X-Chatwoot-Timestamp": good_ts,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["action"] == "HUMAN_DISPATCH_QUEUED"

        # 8. Explicit Chatwoot v3.14.0 compatibility mode (`v3_14_shared_token`)
        monkeypatch.setattr(settings, "chatwoot_webhook_auth_mode", "v3_14_shared_token")
        v314_payload = dict(payload_dict, external_msg_id=f"m_v314_{uuid.uuid4().hex[:6]}")
        r_v314_bad = client.post(
            "/api/webhooks/chatwoot?webhook_token=wrong_token",
            json=v314_payload,
        )
        assert r_v314_bad.status_code == 401
        with SessionFactory() as db:
            assert db.query(Message).filter_by(external_msg_id=v314_payload["external_msg_id"]).count() == 0

        r_v314_ok = client.post(
            f"/api/webhooks/chatwoot?webhook_token={secret}",
            json=v314_payload,
        )
        assert r_v314_ok.status_code == 200
        assert r_v314_ok.json()["action"] == "HUMAN_DISPATCH_QUEUED"


def test_imp01_admin_auth_fail_closed_and_csrf_protection(
    isolated_app_env, monkeypatch: pytest.MonkeyPatch
):
    SessionFactory = isolated_app_env
    token = "test_admin_secret_token_123"
    basic_auth = _make_basic_auth_header("admin", token)

    with TestClient(api_mod.app) as client:
        # 1. Fail closed (503) when ADMIN_API_TOKEN is empty
        monkeypatch.setattr(settings, "admin_api_token", "")
        assert client.get("/").status_code == 503
        assert client.post("/api/system/stop-all", data={"enabled": "true"}).status_code == 503
        assert client.post("/api/groups/simulate-scan", json={}).status_code == 503

        # Restore admin token
        monkeypatch.setattr(settings, "admin_api_token", token)

        # 2. Unauthenticated requests -> 401 (no DB mutation)
        assert client.get("/").status_code == 401
        assert client.get("/api/kpi").status_code == 401
        assert client.get("/api/poc/readiness").status_code == 401
        assert client.post("/api/system/stop-all", data={"enabled": "true"}).status_code == 401
        assert client.post("/api/accounts/acc_sale_1/mode", data={"group_mode": "AI_AUTO", "messenger_mode": "HUMAN_ONLY"}).status_code == 401
        assert client.post("/api/groups/simulate-scan", json={}).status_code == 401

        with SessionFactory() as db:
            assert is_stop_all_enabled(db) is False
            acc1 = db.get(Account, "acc_sale_1")
            assert acc1 is not None and acc1.group_mode == GroupMode.SHADOW.value

        # 3. Authenticated via Basic Auth, but missing CSRF token -> 403 Forbidden (CSRF blocked)
        r_no_csrf = client.post(
            "/api/system/stop-all",
            headers={"Authorization": basic_auth},
            data={"enabled": "true"},
            follow_redirects=False,
        )
        assert r_no_csrf.status_code == 403
        with SessionFactory() as db:
            assert is_stop_all_enabled(db) is False

        # 4. Authenticated via Basic Auth on JSON mutation without CSRF -> 403 Forbidden
        r_basic_json = client.post(
            "/api/groups/simulate-scan",
            headers={"Authorization": basic_auth},
            json={"group_id": "grp_sv", "account_id": "acc_sale_1"},
        )
        assert r_basic_json.status_code == 403

        # 5. Legitimate browser flow: GET / issues signed HttpOnly bridge_csrf cookie + hidden form field
        r_dash = client.get("/", headers={"Authorization": basic_auth})
        assert r_dash.status_code == 200
        assert "CitiLap Auto — Bridge Control Plane" in r_dash.text
        csrf_token = _extract_csrf_token(r_dash.text)
        assert api_mod.CSRF_COOKIE_NAME in client.cookies

        # 6. Cross-origin CSRF attempt even with valid cookie & token -> 403 Forbidden
        r_cross_origin = client.post(
            "/api/system/stop-all",
            headers={"Authorization": basic_auth, "Origin": "https://evil.example"},
            data={"enabled": "true", "csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert r_cross_origin.status_code == 403
        with SessionFactory() as db:
            assert is_stop_all_enabled(db) is False

        # 7. Forged/mismatched CSRF token -> 403 Forbidden
        r_bad_csrf = client.post(
            "/api/system/stop-all",
            headers={"Authorization": basic_auth},
            data={"enabled": "true", "csrf_token": "forged.token"},
            follow_redirects=False,
        )
        assert r_bad_csrf.status_code == 403

        # 8. Legitimate same-origin form submit with matching CSRF cookie + form token -> 303 & updates DB
        r_stop_ok = client.post(
            "/api/system/stop-all",
            headers={"Authorization": basic_auth, "Origin": "http://testserver"},
            data={"enabled": "true", "csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert r_stop_ok.status_code == 303
        with SessionFactory() as db:
            assert is_stop_all_enabled(db) is True

        # Turn STOP_ALL back off and switch acc_sale_1 to AI_AUTO explicitly via CSRF-protected form
        state = client.get("/api/realtime/state", headers={"Authorization": basic_auth}).json()
        assert state["stop_all"] is True
        for version in ("", "stale"):
            client.post(
                "/api/system/stop-all",
                headers={"Authorization": basic_auth, "Origin": "http://testserver"},
                data={"enabled": "false", "csrf_token": csrf_token, "stop_version": version},
                follow_redirects=False,
            )
            with SessionFactory() as db:
                assert is_stop_all_enabled(db) is True
        r_resume_ok = client.post(
            "/api/system/stop-all",
            headers={"Authorization": basic_auth, "Origin": "http://testserver"},
            data={"enabled": "false", "csrf_token": csrf_token, "stop_version": state["stop_version"]},
            follow_redirects=False,
        )
        assert r_resume_ok.status_code == 303
        with SessionFactory() as db:
            assert is_stop_all_enabled(db) is False
        r_mode_ok = client.post(
            "/api/accounts/acc_sale_1/mode",
            headers={"Authorization": basic_auth, "Origin": "http://testserver"},
            data={"group_mode": "AI_AUTO", "messenger_mode": "HUMAN_ONLY", "csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert r_mode_ok.status_code == 303

        # 9. Legitimate API Bearer token on JSON mutation & PoC readiness endpoint
        unique_pid = f"P_API_TEST_{uuid.uuid4().hex[:6]}"
        r_scan = client.post(
            "/api/groups/simulate-scan",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "group_id": "grp_sv",
                "account_id": "acc_sale_1",
                "fb_post_id": unique_pid,
                "author_id": f"fb_u_{uuid.uuid4().hex[:6]}",
                "author_name": "Trần Thị B",
                "content_text": "Cần tìm máy tầm 10tr học kế toán có phím số, pin ổn",
            },
        )
        assert r_scan.status_code == 200
        scan_out = r_scan.json()
        assert scan_out["fb_post_id"] == unique_pid
        assert scan_out["created_task_id"] is not None

        # Verify IMP-05 honest offline readiness endpoint
        r_poc = client.get("/api/poc/readiness", headers={"X-Admin-Token": token})
        assert r_poc.status_code == 200
        poc_data = r_poc.json()
        assert poc_data["execution_scope"] == "OFFLINE_FIXTURE_ONLY"
        assert poc_data["live_poc_verified"] is False
        assert poc_data["checks"]["PoC-6_Personal_Messenger_Tiers"]["live_two_way_verified"] is False
        assert poc_data["checks"]["PoC-6_Personal_Messenger_Tiers"]["status"] == "OFFLINE_CONTRACT_CHECK_ONLY"


def test_imp02_startup_seed_never_auto_escalates_to_ai_auto(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    # Case A: default_shadow_mode=True -> seeds SHADOW (0 AI_AUTO)
    eng_a = make_engine(f"sqlite:///{tmp_path / 'seed_shadow.sqlite'}")
    Base.metadata.create_all(bind=eng_a)
    SessA = sessionmaker(bind=eng_a, expire_on_commit=False)
    monkeypatch.setattr(settings, "default_shadow_mode", True)
    with SessA() as db:
        api_mod.seed_initial_demo_data(db)
        accounts = db.query(Account).all()
        assert len(accounts) == 6
        assert all(a.group_mode != GroupMode.AI_AUTO.value for a in accounts)
        sale1 = db.get(Account, "acc_sale_1")
        assert sale1 is not None and sale1.group_mode == GroupMode.SHADOW.value
        assert sale1.messenger_mode == MessengerMode.HUMAN_ONLY.value
    eng_a.dispose()

    # Case B: default_shadow_mode=False -> seeds OFF (still NEVER auto-escalates to AI_AUTO)
    eng_b = make_engine(f"sqlite:///{tmp_path / 'seed_off.sqlite'}")
    Base.metadata.create_all(bind=eng_b)
    SessB = sessionmaker(bind=eng_b, expire_on_commit=False)
    monkeypatch.setattr(settings, "default_shadow_mode", False)
    with SessB() as db:
        api_mod.seed_initial_demo_data(db)
        accounts = db.query(Account).all()
        assert len(accounts) == 6
        assert all(a.group_mode == GroupMode.OFF.value for a in accounts)
    eng_b.dispose()


def test_imp02_group_enqueue_allowlist_and_final_dispatch_gate(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    transport = FakeTransport()

    acc1 = db_session.get(Account, "acc_sale_1")
    grp_sv = db_session.get(FacebookGroup, "grp_sv")
    assert acc1 is not None and grp_sv is not None

    # 1. Enqueue allowlist: OFF, HUMAN_ONLY, unknown mode, SHADOW, and unassigned account MUST create 0 tasks
    for blocked_mode in (GroupMode.OFF.value, GroupMode.HUMAN_ONLY.value, "UNEXPECTED_MODE"):
        acc1.group_mode = blocked_mode
        db_session.commit()
        post, task = pipeline.process_scanned_post(
            db_session,
            group_id="grp_sv",
            account_id="acc_sale_1",
            fb_post_id=f"P_BLOCKED_{blocked_mode}",
            author_id=f"auth_{blocked_mode}",
            author_name="Khách Test",
            content_text="Cần tìm laptop tầm 10tr học kế toán",
        )
        assert post.status == DiscoveredPostStatus.SKIPPED.value
        assert task is None

    # Unassigned account (acc_sale_2 is NOT assigned to grp_sv) -> 0 tasks even though acc_sale_2 is AI_AUTO
    post_unassigned, task_unassigned = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_2",
        fb_post_id="P_UNASSIGNED_ACC",
        author_id="auth_unassigned",
        author_name="Khách Test",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert post_unassigned.status == DiscoveredPostStatus.SKIPPED.value
    assert task_unassigned is None

    # 2. Enqueue in AI_AUTO, then mutate mode / group permission / assignment / STOP AFTER enqueue
    acc1.group_mode = GroupMode.AI_AUTO.value
    db_session.commit()

    def _enqueue_and_lease(post_suffix: str) -> tuple[Task, int, int]:
        _p, t = pipeline.process_scanned_post(
            db_session,
            group_id="grp_sv",
            account_id="acc_sale_1",
            fb_post_id=f"P_GATE_{post_suffix}",
            author_id=f"auth_gate_{post_suffix}",
            author_name="Khách Gate",
            content_text="Cần tìm laptop tầm 10tr học kế toán",
        )
        assert t is not None
        lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_gate")
        assert lock is not None
        leased = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_gate")
        assert leased is not None and leased.task_id == t.id
        return t, leased.lease_generation, lock.lock_generation

    # 2a. Mode changed to OFF after enqueue -> final dispatch gate blocks & cancels task
    t_off, t_gen, l_gen = _enqueue_and_lease("mode_off")
    acc1.group_mode = GroupMode.OFF.value
    db_session.commit()
    ok_off, reason_off = transport.execute_leased_task(
        db_session,
        task_id=t_off.id,
        worker_id="w_gate",
        task_lease_generation=t_gen,
        account_lock_generation=l_gen,
    )
    assert ok_off is False
    assert reason_off == "GROUP_MODE_NOT_AI_AUTO"
    db_session.refresh(t_off)
    assert t_off.status == TaskStatus.CANCELLED_STALE.value

    # 2b. Mode changed to HUMAN_ONLY after enqueue -> final dispatch gate blocks & cancels task
    acc1.group_mode = GroupMode.AI_AUTO.value
    db_session.commit()
    t_hum, t_gen, l_gen = _enqueue_and_lease("mode_human")
    acc1.group_mode = GroupMode.HUMAN_ONLY.value
    db_session.commit()
    ok_hum, reason_hum = authorize_dispatch(
        db_session,
        task_id=t_hum.id,
        worker_id="w_gate",
        task_lease_generation=t_gen,
        account_lock_generation=l_gen,
    )
    assert ok_hum is False
    assert reason_hum == "GROUP_MODE_NOT_AI_AUTO"
    db_session.refresh(t_hum)
    assert t_hum.status == TaskStatus.CANCELLED_STALE.value

    # 2c. Group comment permission disabled AFTER enqueue -> final dispatch gate blocks & cancels task
    acc1.group_mode = GroupMode.AI_AUTO.value
    db_session.commit()
    t_grp_dis, t_gen, l_gen = _enqueue_and_lease("grp_disabled")
    grp_sv.allow_comment = False
    db_session.commit()
    ok_gdis, reason_gdis = transport.execute_leased_task(
        db_session,
        task_id=t_grp_dis.id,
        worker_id="w_gate",
        task_lease_generation=t_gen,
        account_lock_generation=l_gen,
    )
    assert ok_gdis is False
    assert reason_gdis == "GROUP_COMMENT_DISABLED"
    db_session.refresh(t_grp_dis)
    assert t_grp_dis.status == TaskStatus.CANCELLED_STALE.value

    # 2d. Account unassigned from Group AFTER enqueue -> final dispatch gate blocks & cancels task
    grp_sv.allow_comment = True
    db_session.commit()
    t_unass, t_gen, l_gen = _enqueue_and_lease("unassigned_after")
    grp_sv.assigned_account_id = "acc_sale_2"
    db_session.commit()
    ok_unass, reason_unass = transport.execute_leased_task(
        db_session,
        task_id=t_unass.id,
        worker_id="w_gate",
        task_lease_generation=t_gen,
        account_lock_generation=l_gen,
    )
    assert ok_unass is False
    assert reason_unass == "ACCOUNT_NOT_ASSIGNED_TO_GROUP"
    db_session.refresh(t_unass)
    assert t_unass.status == TaskStatus.CANCELLED_STALE.value

    # 2e. STOP_ALL enabled AFTER enqueue -> final dispatch gate blocks
    grp_sv.assigned_account_id = "acc_sale_1"
    db_session.commit()
    t_stop, t_gen, l_gen = _enqueue_and_lease("stop_after")
    set_stop_all(db_session, enabled=True, actor="test")
    ok_stop, reason_stop = authorize_dispatch(
        db_session,
        task_id=t_stop.id,
        worker_id="w_gate",
        task_lease_generation=t_gen,
        account_lock_generation=l_gen,
    )
    assert ok_stop is False
    assert reason_stop == "STOP_ALL_ACTIVE"
    set_stop_all(db_session, enabled=False, actor="test")
    set_account_stop_flag(db_session, account_id="acc_sale_1", stop_flag=False, actor="test")

    # Zero messages/comments were dispatched across all blocked scenarios!
    assert len(transport.sent_records) == 0

    # 2f. PublishPlan also blocks unassigned account and GROUP_POST when allow_post is disabled after enqueue
    publisher = MetaPagesPublisher(page_id="page_test_1", access_token="token_test")
    with pytest.raises(ValueError, match="not assigned"):
        publisher.create_publish_plan(
            db_session,
            account_id="acc_sale_2",
            target_type="GROUP",
            target_id="grp_sv",
            skus=["CL-DL-5420-01"],
            catalog_adapter=catalog_fixture,
        )

    # Cancel any leftover leased task before testing GROUP_POST gate
    t_stop.status = TaskStatus.CANCELLED_STALE.value
    db_session.commit()

    _plan, t_post = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    lock_p = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_gate")
    assert lock_p is not None
    leased_p = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_gate",
        allowed_types=[TaskType.GROUP_POST.value],
    )
    assert leased_p is not None and leased_p.task_id == t_post.id
    grp_sv.allow_post = False
    db_session.commit()
    ok_post, reason_post = authorize_dispatch(
        db_session,
        task_id=t_post.id,
        worker_id="w_gate",
        task_lease_generation=leased_p.lease_generation,
        account_lock_generation=lock_p.lock_generation,
    )
    assert ok_post is False
    assert reason_post == "GROUP_POST_DISABLED"
    db_session.refresh(t_post)
    assert t_post.status == TaskStatus.CANCELLED_STALE.value


def test_publish_plan_and_fairness_scheduler_and_cli(
    isolated_app_env, db_session: Session, catalog_fixture: CatalogAdapter
):
    publisher = MetaPagesPublisher(page_id="page_test_1", access_token="token_test")
    plan, task = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01", "CL-DL-7420-02"],
        catalog_adapter=catalog_fixture,
    )
    assert plan.status == PublishPlanStatus.PLANNED.value
    assert task.type == TaskType.GROUP_POST.value
    assert task.idempotency_key == f"post:acc_sale_1:{plan.id}"

    # Verify FairnessScheduler Phase 2 80%/20% reservation
    sched = FairnessScheduler(window_seconds=600, slice_seconds=15)
    for _ in range(33):
        sched.record_slice("acc_sale_2", TaskType.MESSENGER_SEND.value, 15.0)
    allowed_order = sched.choose_allowed_task_types(db_session, "acc_sale_2")
    assert allowed_order[0] in (TaskType.GROUP_COMMENT.value, TaskType.GROUP_SCAN.value)
    assert TaskType.MESSENGER_SEND.value not in allowed_order

    # Verify CLI canary (without live browser -> returns 1 UNVERIFIED/NOT_RUN per IMP-06/S3)
    # and post-restore-quarantine commands on isolated temporary DB
    assert cli_mod.main(["canary"]) == 1
    assert cli_mod.main(["post-restore-quarantine", "--set-stop-all"]) == 0
    assert cli_mod.main(["stop-all", "--disable"]) == 0


def test_imp01_admin_dashboard_escapes_untrusted_facebook_html_xss(isolated_app_env):
    """Bổ sung IMP-01: Dashboard must escape untrusted Facebook text/error messages against stored XSS."""
    SessionFactory = isolated_app_env
    token = "test_admin_secret_token_123"
    basic_auth = _make_basic_auth_header("admin", token)

    xss_script = "<script>alert('xss')</script>"
    xss_attr = '" onmouseover="alert(1)'
    xss_img = "<img src=x onerror=alert(1)>"

    with TestClient(api_mod.app) as client:
        with SessionFactory() as db:
            db.add(
                DiscoveredPost(
                    id="dp_xss_1",
                    fb_post_id="P_XSS_1",
                    group_id="grp_sv",
                    author_id="u_xss",
                    author_name=f"User {xss_attr}",
                    content_text=f"Cần mua laptop {xss_script}",
                    rendered_comment_text=f"Render {xss_img}",
                    status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                    assigned_account_id="acc_sale_1",
                    lead_score=80,
                )
            )
            db.add(
                Task(
                    id="tsk_xss_1",
                    account_id="acc_sale_1",
                    origin=TaskOrigin.AI.value,
                    type=TaskType.GROUP_COMMENT.value,
                    priority=10,
                    idempotency_key="comment:P_XSS_1",
                    status=TaskStatus.UNCERTAIN.value,
                    error_message=f"Err {xss_img}",
                )
            )
            db.commit()

        r_dash = client.get("/", headers={"Authorization": basic_auth})
        assert r_dash.status_code == 200
        assert xss_script not in r_dash.text
        assert xss_img not in r_dash.text
        assert 'onmouseover="alert(1)' not in r_dash.text
        assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in r_dash.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in r_dash.text


def test_imp02_cross_session_stale_cache_stop_group_handoff_and_zombie_lease(
    db_session: Session,
):
    """
    SQLite cross-session stale identity-map regressions (distinct from PostgreSQL concurrency tests).
    Verifies authorize_dispatch, acquire_account_lock, and lease_next_task observe changes made by
    another Session (stop_flag, STOP_ALL, Group permissions/assignment, Conversation handoff) and
    that stale/zombie workers cannot mutate task.status before proving valid lease + account lock.
    """
    bind = db_session.get_bind()

    # Pre-populate worker session identity map with cached rows (expire_on_commit=False)
    cached_acc = db_session.get(Account, "acc_sale_1")
    cached_grp = db_session.get(FacebookGroup, "grp_sv")
    assert cached_acc is not None and cached_grp is not None
    assert cached_acc.stop_flag is False
    assert cached_grp.allow_comment is True
    assert is_stop_all_enabled(db_session) is False

    # 1. Operator in another session disables Group allow_comment -> worker gate must observe & cancel
    t_grp = Task(
        id="tsk_stale_grp",
        account_id="acc_sale_1",
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="comment:stale_grp",
        payload_json='{"group_id":"grp_sv","text":"offline"}',
    )
    db_session.add(t_grp)
    db_session.commit()
    lock1 = acquire_account_lock(db_session, "acc_sale_1", "w_stale")
    lease1 = lease_next_task(db_session, "acc_sale_1", "w_stale")
    assert lock1 is not None and lease1 is not None

    with Session(bind) as operator:
        op_grp = operator.get(FacebookGroup, "grp_sv")
        assert op_grp is not None
        op_grp.allow_comment = False
        operator.commit()

    assert cached_grp.allow_comment is True  # Stale in worker identity map
    ok_g, reason_g = authorize_dispatch(
        db_session, t_grp.id, "w_stale", lease1.lease_generation, lock1.lock_generation
    )
    assert ok_g is False
    assert reason_g == "GROUP_COMMENT_DISABLED"
    db_session.refresh(t_grp)
    assert t_grp.status == TaskStatus.CANCELLED_STALE.value
    db_session.commit()  # End read transaction cleanly without expiring identity map

    # Restore allow_comment from operator session
    with Session(bind) as operator:
        op_grp = operator.get(FacebookGroup, "grp_sv")
        assert op_grp is not None
        op_grp.allow_comment = True
        operator.commit()

    # 2. Operator in another session sets STOP_ALL=TRUE -> worker gate must observe despite cached SystemFlag
    set_stop_all(db_session, enabled=False, actor="test_prime_cache")
    t_stop_all = Task(
        id="tsk_stale_stop_all",
        account_id="acc_sale_1",
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="comment:stale_stop_all",
        payload_json='{"group_id":"grp_sv","text":"offline"}',
    )
    db_session.add(t_stop_all)
    db_session.commit()
    lease2 = lease_next_task(db_session, "acc_sale_1", "w_stale")
    assert lease2 is not None

    with Session(bind) as operator:
        set_stop_all(operator, enabled=True, actor="operator")

    ok_sa, reason_sa = authorize_dispatch(
        db_session, t_stop_all.id, "w_stale", lease2.lease_generation, lock1.lock_generation
    )
    assert ok_sa is False
    assert reason_sa == "STOP_ALL_ACTIVE"
    # acquire_account_lock / lease_next_task also observe STOP_ALL from another session
    assert acquire_account_lock(db_session, "acc_sale_1", "w_stale_2") is None
    db_session.rollback()  # Release SQLite read lock before second Session writes

    with Session(bind) as operator:
        set_stop_all(operator, enabled=False, actor="operator")

    # 3. Operator in another session sets acc.stop_flag=True -> worker gate observes stale Account
    # Prime worker cache while stop_flag is still False, then end read transaction without expiring cache
    cached_acc = db_session.get(Account, "acc_sale_1")
    assert cached_acc is not None and cached_acc.stop_flag is False
    db_session.commit()

    with Session(bind) as operator:
        op_acc = operator.get(Account, "acc_sale_1")
        assert op_acc is not None
        op_acc.stop_flag = True
        operator.commit()

    assert cached_acc.stop_flag is False  # Stale in worker identity map
    ok_sf, reason_sf = authorize_dispatch(
        db_session, t_stop_all.id, "w_stale", lease2.lease_generation, lock1.lock_generation
    )
    assert ok_sf is False
    assert reason_sf == "ACCOUNT_STOPPED_OR_INACTIVE"
    with Session(bind) as verifier:
        fresh_t_sf = verifier.get(Task, t_stop_all.id)
        assert fresh_t_sf is not None and fresh_t_sf.status == TaskStatus.LEASED.value

    with Session(bind) as operator:
        op_acc = operator.get(Account, "acc_sale_1")
        assert op_acc is not None
        op_acc.stop_flag = False
        operator.commit()

    # 4. Zombie worker with wrong lease_generation or expired lease MUST NOT cancel/mutate task even if mode=OFF
    # Prime worker cache while group_mode is still AI_AUTO, then end read transaction without expiring cache
    cached_acc = db_session.get(Account, "acc_sale_1")
    cached_t = db_session.get(Task, t_stop_all.id)
    assert cached_acc is not None and cached_acc.group_mode == GroupMode.AI_AUTO.value
    assert cached_t is not None and cached_t.status == TaskStatus.LEASED.value
    db_session.commit()

    with Session(bind) as operator:
        op_acc = operator.get(Account, "acc_sale_1")
        assert op_acc is not None
        op_acc.group_mode = GroupMode.OFF.value
        operator.commit()

    assert cached_acc.group_mode == GroupMode.AI_AUTO.value  # Stale in worker identity map
    ok_zombie, reason_zombie = authorize_dispatch(
        db_session,
        t_stop_all.id,
        "w_stale",
        lease2.lease_generation + 99,  # Wrong task lease generation
        lock1.lock_generation,
    )
    assert ok_zombie is False
    assert reason_zombie == "TASK_LEASE_INVALID_OR_EXPIRED"
    with Session(bind) as verifier:
        fresh_t = verifier.get(Task, t_stop_all.id)
        assert fresh_t is not None and fresh_t.status == TaskStatus.LEASED.value

    # Expired lease_until check after lock acquisition -> rejects without cancelling
    # Prime worker cache with still-valid lease_until before operator expires it
    cached_t = db_session.get(Task, t_stop_all.id)
    assert cached_t is not None and cached_t.lease_until is not None
    cached_lease_until = cached_t.lease_until
    db_session.commit()

    with Session(bind) as operator:
        op_t = operator.get(Task, t_stop_all.id)
        assert op_t is not None
        op_t.lease_until = utcnow() - timedelta(seconds=5)
        operator.commit()

    assert cached_t.lease_until == cached_lease_until  # Stale unexpired lease in worker identity map
    ok_exp, reason_exp = authorize_dispatch(
        db_session,
        t_stop_all.id,
        "w_stale",
        lease2.lease_generation,
        lock1.lock_generation,
    )
    assert ok_exp is False
    assert reason_exp == "TASK_LEASE_INVALID_OR_EXPIRED"
    with Session(bind) as verifier:
        fresh_t2 = verifier.get(Task, t_stop_all.id)
        assert fresh_t2 is not None and fresh_t2.status == TaskStatus.LEASED.value

    # 5. Cross-session Conversation handoff takeover while worker holds cached Conversation(AI_AUTO)
    conv = Conversation(
        id="conv_stale_ho",
        channel_type="PERSONAL",
        account_id="acc_sale_2",
        external_thread_id="th_stale_ho",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    t_msg = Task(
        id="tsk_stale_ho",
        account_id="acc_sale_2",
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="msg:conv_stale_ho:1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=1,
        expected_context_v=1,
        expected_policy_v="policy_v1.0",
    )
    db_session.add_all([conv, t_msg])
    db_session.commit()
    lock2 = acquire_account_lock(db_session, "acc_sale_2", "w_msg")
    lease_msg = lease_next_task(db_session, "acc_sale_2", "w_msg")
    assert lock2 is not None and lease_msg is not None
    assert conv.handoff_state == HandoffState.AI_AUTO.value  # Cached in worker session

    with Session(bind) as operator:
        commit_takeover(operator, conversation_id=conv.id, actor="operator_human")

    assert conv.handoff_state == HandoffState.AI_AUTO.value  # Still stale in worker session
    ok_ho, _reason_ho = authorize_dispatch(
        db_session, t_msg.id, "w_msg", lease_msg.lease_generation, lock2.lock_generation
    )
    assert ok_ho is False
    with Session(bind) as verifier:
        fresh_msg_t = verifier.get(Task, t_msg.id)
        assert fresh_msg_t is not None and fresh_msg_t.status == TaskStatus.CANCELLED_STALE.value


def test_offline_fixture_blocks_real_network_and_telegram():
    """Verify autouse offline fixture blocks real HTTP/Telegram calls even if a token is supplied."""
    with pytest.raises(RuntimeError, match="REAL_NETWORK_BLOCKED_IN_TESTS"):
        with httpx.Client(timeout=1.0) as client:
            client.get("https://example.com")

    tg = TelegramNotifier(bot_token="fake_test_token", chat_id="999999")
    # send_alert catches transport error and returns False without making any real network call
    assert tg.send_alert(title="Offline Test", body="Must not send to Telegram") is False

