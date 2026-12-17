"""Verification tests for Iteration 1 (Vòng 0 Full-Screen + 7-Day Startup Sync + Vòng 1 Leads Real-Time & 100% Items)."""
from __future__ import annotations

import io
import re
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.config import settings
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    ExternalConnection,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    Message,
    SyncCheckpoint,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.realtime_bus import (
    _encode_resp_command,
    _parse_redis_url,
    _read_resp_value,
    publish_realtime_event,
)
from app.core.startup_sync import UnifiedSyncCoordinator
from app.core.worker import BackgroundWorkerManager
from app.db import make_engine
from app.supervisor import supervisor
from app.transport.chatwoot import ChatwootClient


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def loop1_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "loop0_loop1.sqlite"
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
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "loop1_secret_token_789")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login_resp = client.post(
                "/login",
                data={"username": "admin", "password": "loop1_secret_token_789", "next": "/leads"},
                follow_redirects=False,
            )
            assert login_resp.status_code == 303
            yield client, TestingSessionLocal
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_loop0_fullscreen_shell_sync_pill_and_unified_sse(loop1_client) -> None:
    client, _SessionLocal = loop1_client

    css_path = Path(__file__).resolve().parents[1] / "app" / "web" / "static" / "app.css"
    css_text = css_path.read_text(encoding="utf-8")
    assert "max-inline-size: none;" in css_text
    assert "max-inline-size: 1320px;" not in css_text

    leads_html = client.get("/leads")
    assert leads_html.status_code == 200
    assert 'id="global-sync-pill"' in leads_html.text
    assert 'id="leads-load-more-bar"' in leads_html.text
    assert 'id="lead-inspector-dialog"' in leads_html.text

    sync_stat = client.get("/api/sync/status")
    assert sync_stat.status_code == 200
    assert sync_stat.json()["ok"] is True
    assert sync_stat.json()["sync"]["lookback_days"] == 7

    csrf = _extract_csrf(leads_html.text)
    trig = client.post(
        "/api/sync/trigger",
        data={"csrf_token": csrf, "lookback_days": "7"},
        headers={"Accept": "application/json"},
    )
    assert trig.status_code == 200
    assert trig.json()["ok"] is True

    sse = client.get("/api/realtime/stream?once=true")
    assert sse.status_code == 200
    assert "text/event-stream" in sse.headers["content-type"]
    assert '"type": "connected"' in sse.text


def test_redis_tls_before_auth(monkeypatch):
    import ssl
    from unittest.mock import Mock
    from app.core import realtime_bus as bus

    raw, secure = Mock(), Mock()
    monkeypatch.setattr(bus.socket, "create_connection", lambda *args, **kwargs: raw)
    wrap = Mock(return_value=secure)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    secure.makefile.return_value = io.BytesIO(b"+OK\r\n")
    connect = bus._RedisRespPubSubBridge()._connect_and_auth
    url = "rediss://:fixture@cache.test"
    assert connect(url) is secure
    wrap.assert_called_once_with(raw, server_hostname="cache.test")
    secure.sendall.assert_called_once()
    wrap.side_effect = ssl.SSLCertVerificationError()
    with pytest.raises(ssl.SSLCertVerificationError):
        connect(url)
    raw.sendall.assert_not_called()
    raw.close.assert_called_once()


def test_loop0_redis_resp2_codec_and_graceful_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    encoded = _encode_resp_command("PUBLISH", "citilap:realtime", '{"ok":true}')
    assert encoded.startswith(b"*3\r\n$7\r\nPUBLISH\r\n")

    buf = io.BytesIO(b"*3\r\n$7\r\nmessage\r\n$16\r\ncitilap:realtime\r\n$11\r\n{\"seq\":123}\r\n")
    parsed = _read_resp_value(buf)
    assert parsed == ["message", "citilap:realtime", '{"seq":123}']

    host, port, user, pw, db_num = _parse_redis_url("redis://:secret_pw@127.0.0.1:6379/2")
    assert (host, port, user, pw, db_num) == ("127.0.0.1", 6379, None, "secret_pw", 2)

    # Empty / unreachable Redis must never raise when publishing realtime events
    monkeypatch.setattr(settings, "redis_url", "")
    seq = publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": "dp_1"})
    assert seq >= 1


def test_loop0_startup_7d_sync_meta_pancake_and_chatwoot_even_in_heuristic_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "sync_7d.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    # Important: AI offline heuristic mode + offline_test_mode=False must STILL allow message history sync!
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(settings, "chatwoot_api_access_token", "cw_test_token")
    monkeypatch.setattr(settings, "chatwoot_account_id", 1)

    now = utcnow()
    recent_iso = (now - timedelta(days=2)).isoformat()
    old_iso = (now - timedelta(days=12)).isoformat()
    recent_epoch = int((now - timedelta(days=1)).timestamp())
    old_epoch = int((now - timedelta(days=15)).timestamp())

    def _mock_meta_handler(req: httpx.Request) -> httpx.Response:
        after = req.url.params.get("after")
        if not after:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "t_meta_p1",
                            "updated_time": recent_iso,
                            "senders": {"data": [{"id": "psid_1", "name": "Khách Meta 2 Ngày"}]},
                            "messages": {
                                "data": [
                                    {
                                        "id": "m_meta_recent_1",
                                        "message": "Shop tư vấn laptop tầm 10tr",
                                        "created_time": recent_iso,
                                        "from": {"id": "psid_1", "name": "Khách Meta 2 Ngày"},
                                    },
                                    {
                                        "id": "m_meta_old_skip",
                                        "message": "Tin nhắn cũ 12 ngày trước phải bỏ qua",
                                        "created_time": old_iso,
                                        "from": {"id": "psid_1", "name": "Khách Meta 2 Ngày"},
                                    },
                                ]
                            },
                        }
                    ],
                    "paging": {"cursors": {"after": "cur_page_2"}, "next": "https://graph.facebook.com/next"},
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "t_meta_p2",
                        "updated_time": recent_iso,
                        "senders": {"data": [{"id": "psid_2", "name": "Khách Meta Trang 2"}]},
                        "messages": {
                            "data": [
                                {
                                    "id": "m_meta_recent_2",
                                    "message": "Còn ThinkPad T14 không shop?",
                                    "created_time": recent_iso,
                                    "from": {"id": "psid_2", "name": "Khách Meta Trang 2"},
                                }
                            ]
                        },
                    },
                    {
                        "id": "t_meta_old_thread",
                        "updated_time": old_iso,
                        "senders": {"data": [{"id": "psid_old", "name": "Khách Cũ 12 Ngày"}]},
                        "messages": {"data": []},
                    },
                ]
            },
        )

    def _mock_pancake_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/conversations"):
            return httpx.Response(
                200,
                json={
                    "conversations": [
                        {
                            "id": "pk_c_recent",
                            "customer_id": "pk_u_1",
                            "customer_name": "Khách Pancake 2 Ngày",
                            "updated_at": recent_iso,
                        },
                        {
                            "id": "pk_c_old",
                            "customer_id": "pk_u_old",
                            "customer_name": "Khách Pancake 12 Ngày",
                            "updated_at": old_iso,
                        },
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "messages": [
                    {
                        "id": "pk_m_1",
                        "message": "Máy này pin mấy tiếng ạ?",
                        "inserted_at": recent_iso,
                        "from": {"id": "pk_u_1", "name": "Khách Pancake 2 Ngày"},
                    }
                ]
            },
        )

    def _mock_cw_handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/api/v1/accounts/1/inboxes":
            return httpx.Response(200, json={"payload": [{"id": 101, "name": "Sale 1"}]})
        if p == "/api/v1/accounts/1/conversations" and req.method == "GET":
            pg = req.url.params.get("page", "1")
            if pg == "1":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "payload": [
                                {
                                    "id": 9001,
                                    "inbox_id": 101,
                                    "created_at": recent_epoch,
                                    "last_activity_at": recent_epoch,
                                    "meta": {"sender": {"name": "Khách Chatwoot 1 Ngày", "identifier": "cw_th_9001"}},
                                },
                                {
                                    "id": 9002,
                                    "inbox_id": 101,
                                    "created_at": old_epoch,
                                    "last_activity_at": old_epoch,
                                    "meta": {"sender": {"name": "Khách Chatwoot Cũ 15 Ngày", "identifier": "cw_th_9002"}},
                                },
                            ]
                        }
                    },
                )
            return httpx.Response(200, json={"data": {"payload": []}})
        if p == "/api/v1/accounts/1/conversations/9001/messages":
            return httpx.Response(
                200,
                json={
                    "payload": [
                        {
                            "id": 77001,
                            "content": "Anh muốn xem máy Dell Latitude 5420",
                            "message_type": 0,
                            "private": False,
                            "created_at": recent_epoch,
                        },
                        {
                            "id": 77002,
                            "content": "Ghi chú nội bộ không được đồng bộ như tin nhắn",
                            "message_type": 1,
                            "private": True,
                            "created_at": recent_epoch,
                        },
                        {
                            "id": 77003,
                            "content": "Tin echo từ Bridge",
                            "message_type": 1,
                            "private": False,
                            "source_id": "br:disp_echo_1",
                            "created_at": recent_epoch,
                        },
                    ]
                },
            )
        if p == "/api/v1/accounts/1/webhooks":
            return httpx.Response(200, json={"payload": [{"id": 1, "url": "http://host.docker.internal:8080/api/webhooks/chatwoot"}]})
        if "/contacts" in p or "/conversations" in p:
            return httpx.Response(200, json={"id": 9001, "payload": {"contact": {"id": 501}}})
        return httpx.Response(200, json={})

    try:
        with SessionFactory() as db:
            db.add(
                Account(
                    id="acc_sale_1",
                    name="Sale 1",
                    channel_type=ChannelType.PERSONAL.value,
                    chatwoot_inbox_id=101,
                    group_mode=GroupMode.SHADOW.value,
                    messenger_mode=MessengerMode.HUMAN_ONLY.value,
                    status=AccountStatus.ACTIVE.value,
                )
            )
            db.add(
                ExternalConnection(
                    id="conn_meta_sync",
                    connector_type="meta_page",
                    label="Fanpage Test",
                    external_id="page_111",
                    perm_level="full",
                    enabled=True,
                    status="CONNECTED",
                    credentials_encrypted=encrypt_credentials_dict({"page_id": "page_111", "page_token": "EAA_TOK"}),
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                ExternalConnection(
                    id="conn_pk_sync",
                    connector_type="pancake_chat",
                    label="Pancake Test",
                    external_id="pk_page_222",
                    perm_level="full",
                    enabled=True,
                    status="CONNECTED",
                    credentials_encrypted=encrypt_credentials_dict(
                        {"page_id": "pk_page_222", "page_access_token": "PK_TOK"}
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )
            db.commit()

        coord = UnifiedSyncCoordinator()
        meta_cli = httpx.Client(transport=httpx.MockTransport(_mock_meta_handler))
        pk_cli = httpx.Client(transport=httpx.MockTransport(_mock_pancake_handler))
        cw_cli = ChatwootClient(
            base_url="http://127.0.0.1:3000",
            api_token="cw_test_token",
            chatwoot_account_id=1,
            dry_run=False,
            http_client=httpx.Client(transport=httpx.MockTransport(_mock_cw_handler)),
        )
        res = coord.run_7d_sync_once(
            SessionFactory,
            lookback_days=7,
            meta_client=meta_cli,
            pancake_client=pk_cli,
            chatwoot_client=cw_cli,
        )
        assert res["ok"] is True
        assert res["total_sources"] == 3

        with SessionFactory() as db:
            # Meta imported both recent pages, skipped 12d old message/thread
            assert db.query(Message).filter(Message.external_msg_id == "m_meta_recent_1").first() is not None
            assert db.query(Message).filter(Message.external_msg_id == "m_meta_recent_2").first() is not None
            assert db.query(Message).filter(Message.external_msg_id == "m_meta_old_skip").first() is None
            assert db.query(Conversation).filter(Conversation.customer_name == "Khách Cũ 12 Ngày").first() is None

            # Pancake imported recent, skipped 12d old
            assert db.query(Conversation).filter(Conversation.customer_name == "Khách Pancake 2 Ngày").first() is not None
            assert db.query(Conversation).filter(Conversation.customer_name == "Khách Pancake 12 Ngày").first() is None

            # Chatwoot imported 9001 & 77001, skipped 15d old 9002, private note, and br: echo
            cw_conv = db.query(Conversation).filter(Conversation.chatwoot_conversation_id == 9001).first()
            assert cw_conv is not None
            assert db.query(Conversation).filter(Conversation.chatwoot_conversation_id == 9002).first() is None
            assert db.query(Message).filter(Message.chatwoot_message_id == 77001).first() is not None
            assert db.query(Message).filter(Message.chatwoot_message_id == 77002).first() is None
            assert db.query(Message).filter(Message.chatwoot_message_id == 77003).first() is None

            # Checkpoints saved
            cps = db.query(SyncCheckpoint).all()
            assert len(cps) == 3
            assert all(cp.initial_7d_done is True and cp.status == "SYNCED" for cp in cps)
    finally:
        eng.dispose()


def test_loop1_leads_loads_all_85_items_accurate_filters_and_450_tasks(loop1_client) -> None:
    client, SessionLocal = loop1_client
    now = utcnow()

    with SessionLocal() as db:
        grp = db.query(FacebookGroup).first()
        assert grp is not None

        # Seed 450 older tasks + 85 discovered posts; place phone & accounting use-case leads at indices 78-84 (beyond old 60 & 120 caps!)
        for idx in range(85):
            pid = f"dp_scale_{idx:03d}"
            created_ts = now - timedelta(minutes=idx * 5)
            if idx >= 78:
                content = f"Mình cần mua laptop học kế toán có phím số tầm 10tr (#{idx}), sđt 09876543{idx:02d}"
                author = f"Khách SĐT Cuối {idx}"
            else:
                content = f"Cần tìm laptop gaming cấu hình ổn định tầm 15tr (#{idx})"
                author = f"Khách Gaming {idx}"
            db.add(
                DiscoveredPost(
                    id=pid,
                    fb_post_id=f"fb_scale_{idx:03d}",
                    group_id=grp.id,
                    author_id=f"au_{idx:03d}",
                    author_name=author,
                    content_text=content,
                    status=DiscoveredPostStatus.SHADOW_LOGGED.value if idx != 80 else DiscoveredPostStatus.NEW.value,
                    assigned_account_id="acc_sale_1",
                    intent="BUY_LAPTOP",
                    lead_score=85,
                    rendered_comment_text="Dạ shop sẵn hàng Dell Latitude chuẩn kho ạ.",
                    created_at=created_ts,
                )
            )
        db.flush()

        # Attach 450 tasks to older posts + 1 FAILED task on dp_scale_080 so task decoration >400 cap is proven
        for tidx in range(450):
            target_pid = "dp_scale_080" if tidx == 449 else f"dp_scale_{tidx % 70:03d}"
            db.add(
                Task(
                    id=f"tsk_scale_{tidx:04d}",
                    account_id="acc_sale_1",
                    discovered_post_id=target_pid,
                    origin=TaskOrigin.AI.value,
                    type=TaskType.GROUP_COMMENT.value,
                    idempotency_key=f"idem_scale_{tidx:04d}",
                    status=TaskStatus.FAILED.value if tidx == 449 else TaskStatus.SUCCEEDED.value,
                    error_message="MOCK_ERR" if tidx == 449 else None,
                    created_at=now - timedelta(hours=10) + timedelta(seconds=tidx),
                )
            )
        db.commit()

    # 1. Paginate through ALL 85 items via /api/leads/items (50 + 35 = 85)
    p1 = client.get("/api/leads/items?limit=50")
    assert p1.status_code == 200
    b1 = p1.json()
    assert b1["ok"] is True
    assert len(b1["items"]) == 50
    assert b1["has_more"] is True
    assert b1["total_matched"] == 85
    assert b1["next_cursor"]

    p2 = client.get(f"/api/leads/items?limit=50&cursor={b1['next_cursor']}")
    assert p2.status_code == 200
    b2 = p2.json()
    assert len(b2["items"]) == 35
    assert b2["has_more"] is False
    all_ids = [it["id"] for it in b1["items"]] + [it["id"] for it in b2["items"]]
    assert len(set(all_ids)) == 85

    # 2. Phone filter & Use-Case filter accurately find posts 78..84 (previously dropped by .limit(120)!)
    ph_res = client.get("/api/leads/items?has_phone=1&limit=50")
    assert ph_res.status_code == 200
    ph_ids = {it["id"] for it in ph_res.json()["items"]}
    assert ph_res.json()["total_matched"] == 7
    for idx in range(78, 85):
        assert f"dp_scale_{idx:03d}" in ph_ids

    uc_res = client.get("/leads?has_phone=1&use_case=K%E1%BA%BF+to%C3%A1n+%2F+V%C4%83n+ph%C3%B2ng")
    assert uc_res.status_code == 200
    assert "0987654378" in uc_res.text
    assert "0987654384" in uc_res.text

    # 3. Task status on dp_scale_080 is accurately attached despite 450 tasks in DB
    delta_80 = client.get("/api/leads/items?post_ids_csv=dp_scale_080")
    assert delta_80.status_code == 200
    item_80 = delta_80.json()["items"][0]
    assert item_80["task"] is not None
    assert item_80["task"]["status"] == TaskStatus.FAILED.value
    assert item_80["is_retry"] is True


def test_loop1_worker_persistence_honors_stop_all(loop1_client, monkeypatch: pytest.MonkeyPatch) -> None:
    client, SessionLocal = loop1_client
    csrf = _extract_csrf(client.get("/leads").text)

    # Start worker via endpoint -> persists WORKER_AUTO_SCAN_ENABLED = TRUE
    r_start = client.post(
        "/api/system/worker/toggle",
        data={
            "csrf_token": csrf,
            "action": "start",
            "interval_seconds": "45",
            "max_post_age_hours": "3",
        },
        headers={"Accept": "application/json"},
    )
    assert r_start.status_code == 200 and r_start.json()["worker"]["running"] is True

    r_stop = client.post(
        "/api/system/worker/toggle",
        data={"csrf_token": csrf, "action": "stop"},
        headers={"Accept": "application/json"},
    )
    assert r_stop.status_code == 200 and r_stop.json()["worker"]["running"] is False

    with SessionLocal() as db:
        flag = db.get(SystemFlag, "WORKER_AUTO_SCAN_ENABLED")
        assert flag is not None and flag.value == "FALSE"
        flag.value = "TRUE"
        set_stop_all(db, enabled=True, actor="test")
        db.commit()

    # Simulate fresh BackgroundWorkerManager restore with offline_test_mode=False
    fresh_mgr = BackgroundWorkerManager()
    monkeypatch.setattr(settings, "offline_test_mode", False)
    try:
        with SessionLocal() as db:
            restored = fresh_mgr.restore_persisted_state(db)
            assert restored is True
            assert fresh_mgr.status()["interval_seconds"] == 45.0
            assert fresh_mgr.status()["max_post_age_hours"] == 3.0
            # Verify STOP_ALL still blocks any execution tick even when worker is restored!
            cycle_res = fresh_mgr.run_single_cycle(SessionLocal)
            assert cycle_res["action"] == "STOP_ALL_ACTIVE"
    finally:
        fresh_mgr.stop()
