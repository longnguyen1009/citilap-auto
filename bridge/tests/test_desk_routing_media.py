"""Offline regression tests for Pancake->Meta routing parity, stub-HTTP dispatch, and media URL semantics."""
from __future__ import annotations

import io
import json
from typing import Any

import httpx
import pytest
from PIL import Image

from app.autosale import inbox_pro
from app.autosale.inbox_projection import build_thread_contract
from app.config import settings
from app.connectors import pancake_chat
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.engine import set_stop_all
from app.core.message_semantics import (
    classify_message_content,
    is_safe_inbound_media_path,
    sanitize_message_media_url,
    upsert_message_content,
)
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    GroupMode,
    HandoffState,
    MediaAsset,
    MediaFolder,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import (
    AccountWorkerOrchestrator,
    extract_pancake_meta_psid,
    parse_pancake_thread_target,
    resolve_pancake_outbound_route,
)


def _install_stub_http(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Route all connector `httpx.Client` calls through an in-memory MockTransport (no network)."""
    recorded: list[httpx.Request] = []
    real_client = httpx.Client

    def _wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    def _fake_client(*args: Any, **kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(_wrapped))

    monkeypatch.setattr(httpx, "Client", _fake_client)
    return recorded


def _make_account(
    acc_id: str,
    *,
    channel_type: str = ChannelType.FANPAGE.value,
    status: str = AccountStatus.ACTIVE.value,
    stop_flag: bool = False,
) -> Account:
    return Account(
        id=acc_id,
        name=acc_id,
        persona_id="sale_1",
        channel_type=channel_type,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        status=status,
        stop_flag=stop_flag,
        created_at=utcnow(),
    )


def _make_conn(
    conn_id: str,
    *,
    connector_type: str,
    account_id: str,
    external_id: str,
    enabled: bool = True,
    status: str = "CONNECTED",
    token: str = "",
) -> ExternalConnection:
    creds: dict[str, Any] = {}
    if token:
        if connector_type == "pancake_chat":
            creds = {
                "page_id": external_id,
                "page_access_token": token,
                "api_base_url": "https://pancake.invalid",
            }
        elif connector_type == "meta_page":
            creds = {"page_id": external_id, "page_token": token}
    return ExternalConnection(
        id=conn_id,
        connector_type=connector_type,
        label=conn_id,
        account_id=account_id,
        external_id=external_id,
        perm_level="full",
        enabled=enabled,
        status=status,
        credentials_encrypted=encrypt_credentials_dict(creds) if creds else "",
        created_at=utcnow(),
        updated_at=utcnow(),
    )


def _make_conv_and_task(
    *,
    conv_id: str,
    task_id: str,
    account_id: str,
    ext_thread: str,
    channel_type: str = ChannelType.FANPAGE.value,
    task_account_id: str | None = None,
    payload_ext_thread: str | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> tuple[Conversation, Task]:
    conv = Conversation(
        id=conv_id,
        channel_type=channel_type,
        account_id=account_id,
        external_thread_id=ext_thread,
        customer_name="Khach Test",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    payload: dict[str, Any] = {
        "text": "Chao anh",
        "external_thread_id": ext_thread if payload_ext_thread is None else payload_ext_thread,
        **(extra_payload or {}),
    }
    task = Task(
        id=task_id,
        account_id=task_account_id or account_id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key=f"idem_{task_id}",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(payload, ensure_ascii=False),
        created_at=utcnow(),
    )
    return conv, task


def _contract(
    conv: Conversation,
    acc: Account,
    conns: list[ExternalConnection],
    stopped: bool = False,
    ctx: ConversationContext | None = None,
) -> dict[str, Any]:
    return build_thread_contract(conv, acc, ctx, conns, stopped)


def test_parse_and_extract_pancake_meta_psid_strict() -> None:
    assert parse_pancake_thread_target("pancake:12345:12345_67890") == ("12345", "12345_67890")
    assert parse_pancake_thread_target("pancake: 12345:12345_67890") is None
    assert parse_pancake_thread_target("pancake:12345: 12345_67890") is None
    assert parse_pancake_thread_target("pancake:12345:12345_67890 ") is None
    assert parse_pancake_thread_target("pancake:123 45:12345_67890") is None
    assert parse_pancake_thread_target("pancake:missing_conv") is None
    assert parse_pancake_thread_target("meta_msg:12345:67890") is None

    assert extract_pancake_meta_psid("12345", "12345_67890") == "67890"
    assert extract_pancake_meta_psid("12345", "other_67890") is None
    assert extract_pancake_meta_psid("12345", "12345_abc") is None
    assert extract_pancake_meta_psid("12345", "12345_ 67890") is None
    assert extract_pancake_meta_psid("12345", "12345_67890 ") is None
    assert extract_pancake_meta_psid("12345", "12345_\u00b2\u00b3") is None
    assert extract_pancake_meta_psid("12345", "12345_") is None


@pytest.mark.parametrize(
    "bad_thread",
    [
        "pancake: 2002:2002_555",
        "pancake:2002: 2002_555",
        "pancake:2002:2002_555 ",
        " pancake:2002:2002_555",
        "pancake:20 02:2002_555",
        "pancake:missing_conv",
    ],
)
@pytest.mark.parametrize("other_status", ["CONNECTED", "NEEDS_AUTH"])
def test_whitespace_and_malformed_pancake_targets_fail_closed_no_http(
    db_session, monkeypatch, bad_thread: str, other_status: str
) -> None:
    """Blocker 1: malformed/whitespace pancake targets must never bypass routing into cross-account send."""
    set_stop_all(db_session, enabled=False, actor="test")
    reqs = _install_stub_http(monkeypatch, lambda r: httpx.Response(200, json={"id": "should_not_send"}))
    acc_a = _make_account("acc_ws_a")
    acc_b = _make_account("acc_ws_b")
    conn_pk_b = _make_conn(
        "conn_pk_ws_b",
        connector_type="pancake_chat",
        account_id=acc_b.id,
        external_id="2002",
        status=other_status,
        token="tok_b",
    )
    conv, task = _make_conv_and_task(
        conv_id="c_ws", task_id="t_ws", account_id=acc_a.id, ext_thread=bad_thread
    )
    db_session.add_all([acc_a, acc_b, conn_pk_b, conv, task])
    db_session.commit()

    contract = _contract(conv, acc_a, [conn_pk_b])
    assert contract["capabilities"]["send_text"] is False
    assert contract["capabilities"]["send_media"] is False

    res = AccountWorkerOrchestrator().run_account_tick(db_session, account_id=acc_a.id, only_task_id=task.id)
    assert res["ok"] is False
    assert res["detail"] == "UNSUPPORTED_CONNECTOR_TARGET"
    assert reqs == []
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED.value
    assert db_session.get(AccountLock, acc_b.id) is None


def test_unseeded_pancake_thread_fails_closed_no_legacy_unseeded_branch(db_session, monkeypatch) -> None:
    """Blocker 2a: zero matching connections must fail closed in both projection and worker."""
    set_stop_all(db_session, enabled=False, actor="test")
    reqs = _install_stub_http(monkeypatch, lambda r: httpx.Response(200, json={"id": "should_not_send"}))
    acc = _make_account("acc_unseeded_pk")
    conv, task = _make_conv_and_task(
        conv_id="c_unseeded",
        task_id="t_unseeded",
        account_id=acc.id,
        ext_thread="pancake:unseeded_pg:unseeded_pg_123",
    )
    db_session.add_all([acc, conv, task])
    db_session.commit()

    route = resolve_pancake_outbound_route(
        account_id=acc.id,
        account_channel_type=acc.channel_type,
        conversation_channel_type=conv.channel_type,
        external_thread_id=conv.external_thread_id,
        connections=[],
    )
    assert route.provider == "blocked"
    assert route.reason == "PANCAKE_CONNECTION_UNAVAILABLE"

    contract = _contract(conv, acc, [])
    assert contract["capabilities"]["send_text"] is False
    assert contract["capabilities"]["send_media"] is False

    res = AccountWorkerOrchestrator().run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)
    assert res["ok"] is False
    assert res["detail"] == "PANCAKE_CONNECTION_UNAVAILABLE"
    assert reqs == []
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED.value


@pytest.mark.parametrize(
    ("scenario", "expected_ok", "expected_detail"),
    [
        ("cross_account", False, "PANCAKE_CONNECTION_ACCOUNT_MISMATCH"),
        ("absent", False, "PANCAKE_CONNECTION_UNAVAILABLE"),
        ("disconnected", False, "PANCAKE_CONNECTION_NOT_CONNECTED"),
        ("non_fanpage", False, "PANCAKE_CHANNEL_MISMATCH"),
        ("whitespace_peer", False, "UNSUPPORTED_CONNECTOR_TARGET"),
        ("colon_peer", False, "UNSUPPORTED_CONNECTOR_TARGET"),
        ("healthy_same_account", True, "pk_out_pk_legacy_ok"),
    ],
)
def test_legacy_acc_pancake_routes_through_single_fail_closed_resolver(
    db_session, monkeypatch, scenario: str, expected_ok: bool, expected_detail: str
) -> None:
    """Blocker 2b: legacy `acc_pancake_*` threads enforce ownership, status, channel, and lock via stub HTTP."""
    set_stop_all(db_session, enabled=False, actor="test")
    acc_channel = ChannelType.PERSONAL.value if scenario == "non_fanpage" else ChannelType.FANPAGE.value
    acc_pk = _make_account("acc_pancake_9999", channel_type=acc_channel)
    acc_other = _make_account("acc_b2_owner")
    conns: list[ExternalConnection] = []
    raw_tid = "raw_conv_1"
    if scenario == "cross_account":
        conns.append(
            _make_conn("conn_pk_other", connector_type="pancake_chat", account_id=acc_other.id, external_id="9999", token="tok_b2")
        )
    elif scenario == "disconnected":
        conns.append(
            _make_conn("conn_pk_dis", connector_type="pancake_chat", account_id=acc_pk.id, external_id="9999", status="NEEDS_AUTH", token="tok_a")
        )
    elif scenario in ("non_fanpage", "whitespace_peer", "colon_peer", "healthy_same_account"):
        conns.append(
            _make_conn("conn_pk_ok", connector_type="pancake_chat", account_id=acc_pk.id, external_id="9999", token="tok_ok")
        )
    if scenario == "whitespace_peer":
        raw_tid = " raw_conv_1"
    elif scenario == "colon_peer":
        raw_tid = "a:b"

    conv, task = _make_conv_and_task(
        conv_id=f"c_leg_{scenario}",
        task_id=f"t_leg_{scenario}",
        account_id=acc_pk.id,
        ext_thread=raw_tid,
        channel_type=acc_channel,
    )
    db_session.add_all([acc_pk, acc_other, *conns, conv, task])
    db_session.commit()

    lock_seen: list[str | None] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        lk = db_session.get(AccountLock, acc_pk.id)
        lock_seen.append(lk.lock_owner if lk is not None else None)
        assert req.url.params.get("page_access_token") == "tok_ok"
        assert "/pages/9999/conversations/raw_conv_1/messages" in req.url.path
        return httpx.Response(200, json={"success": True, "id": "pk_legacy_ok"})

    reqs = _install_stub_http(monkeypatch, _handler)
    res = AccountWorkerOrchestrator().run_account_tick(db_session, account_id=acc_pk.id, only_task_id=task.id)
    assert res["ok"] is expected_ok
    assert res["detail"] == expected_detail
    assert db_session.get(AccountLock, acc_other.id) is None
    if expected_ok:
        assert len(reqs) == 1
        assert len(lock_seen) == 1 and lock_seen[0] is not None
    else:
        assert reqs == []
        db_session.refresh(task)
        assert task.status == TaskStatus.FAILED.value


def test_pancake_reply_conversation_account_constrained_defense_in_depth(db_session, monkeypatch) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    reqs = _install_stub_http(monkeypatch, lambda r: httpx.Response(200, json={"success": True, "id": "nope"}))
    acc_a = _make_account("acc_pk_dd_a")
    acc_b = _make_account("acc_pk_dd_b")
    acc_p = _make_account("acc_pk_dd_pers", channel_type=ChannelType.PERSONAL.value)
    db_session.add_all([
        acc_a,
        acc_b,
        acc_p,
        _make_conn("conn_dd_b", connector_type="pancake_chat", account_id=acc_b.id, external_id="pg_dd", token="tok_b"),
        _make_conn("conn_dd_dis", connector_type="pancake_chat", account_id=acc_a.id, external_id="pg_dis", status="NEEDS_AUTH", token="tok_dis"),
        _make_conn("conn_dd_dup1", connector_type="pancake_chat", account_id=acc_a.id, external_id="pg_dup", token="tok_1"),
        _make_conn("conn_dd_dup2", connector_type="pancake_chat", account_id=acc_a.id, external_id="pg_dup", token="tok_2"),
        _make_conn("conn_dd_pers", connector_type="pancake_chat", account_id=acc_p.id, external_id="pg_p", token="tok_p"),
    ])
    db_session.commit()

    # Cross-account, disconnected, ambiguous, and non-FANPAGE all rejected before HTTP.
    assert pancake_chat._resolve_pancake_connection(db_session, "pg_dd", account_id=acc_a.id) is None
    assert pancake_chat._resolve_pancake_connection(db_session, "conn_dd_b", account_id=acc_a.id) is None
    assert pancake_chat._resolve_pancake_connection(db_session, "pg_dup", account_id=acc_a.id) is None

    r_x = pancake_chat.pancake_reply_conversation(
        db_session, conversation_id="c1", message="hi", connection_id="conn_dd_b", account_id=acc_a.id
    )
    r_d = pancake_chat.pancake_reply_conversation(
        db_session, conversation_id="c1", message="hi", connection_id="conn_dd_dis", account_id=acc_a.id
    )
    r_p = pancake_chat.pancake_reply_conversation(
        db_session, conversation_id="c1", message="hi", connection_id="conn_dd_pers", account_id=acc_p.id
    )
    assert r_x["ok"] is False and r_d["ok"] is False and "NOT_CONNECTED" in r_d["error"]
    assert r_p["ok"] is False and r_p["error"] == "PANCAKE_CHANNEL_MISMATCH"
    assert reqs == []


@pytest.mark.parametrize("pk_mode", ["absent", "disabled"])
@pytest.mark.parametrize(
    ("meta_status", "meta_stop"),
    [
        (AccountStatus.ACTIVE.value, False),
        (AccountStatus.PAUSED.value, False),
        (AccountStatus.ACTIVE.value, True),
    ],
)
def test_cross_account_meta_fallback_blocked_stub_http(
    db_session, monkeypatch, pk_mode: str, meta_status: str, meta_stop: bool
) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    reqs = _install_stub_http(monkeypatch, lambda r: httpx.Response(200, json={"message_id": "m_nope"}))
    acc_a = _make_account("acc_pk_owner")
    acc_b = _make_account("acc_meta_other", status=meta_status, stop_flag=meta_stop)
    conns = [
        _make_conn("conn_meta_b", connector_type="meta_page", account_id=acc_b.id, external_id="1001", token="tok_meta_b"),
    ]
    if pk_mode == "disabled":
        conns.append(
            _make_conn(
                "conn_pk_a_off",
                connector_type="pancake_chat",
                account_id=acc_a.id,
                external_id="1001",
                enabled=False,
                status="DISCONNECTED",
                token="tok_pk_a",
            )
        )
    conv, task = _make_conv_and_task(
        conv_id=f"c_xmeta_{pk_mode}_{meta_status}_{meta_stop}",
        task_id=f"t_xmeta_{pk_mode}_{meta_status}_{meta_stop}",
        account_id=acc_a.id,
        ext_thread="pancake:1001:1001_999888",
    )
    db_session.add_all([acc_a, acc_b, *conns, conv, task])
    db_session.commit()

    contract = _contract(conv, acc_a, conns)
    assert contract["capabilities"]["send_text"] is False
    assert contract["capabilities"]["send_media"] is False
    assert contract["source_refs"]["connection_id"] is None

    res = AccountWorkerOrchestrator().run_account_tick(db_session, account_id=acc_a.id, only_task_id=task.id)
    assert res["ok"] is False
    assert res["detail"] == "CROSS_ACCOUNT_FALLBACK_BLOCKED"
    assert reqs == []
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED.value
    assert db_session.get(AccountLock, acc_b.id) is None


def test_cross_account_pancake_and_conversation_account_mismatch_blocked(db_session, monkeypatch) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    reqs = _install_stub_http(monkeypatch, lambda r: httpx.Response(200, json={"success": True, "id": "p_nope"}))
    acc_a = _make_account("acc_a_xpk")
    acc_b = _make_account("acc_b_xpk")
    conn_pk_b = _make_conn("conn_pk_b", connector_type="pancake_chat", account_id=acc_b.id, external_id="2002", token="tok_pk_b")
    conv, task = _make_conv_and_task(
        conv_id="c_xpk", task_id="t_xpk", account_id=acc_a.id, ext_thread="pancake:2002:2002_555666"
    )
    # Task on acc_a pointing to a conversation owned by acc_b.
    conv_b, task_mismatch = _make_conv_and_task(
        conv_id="c_conv_b",
        task_id="t_conv_mismatch",
        account_id=acc_b.id,
        task_account_id=acc_a.id,
        ext_thread="pancake:2002:2002_555666",
    )
    db_session.add_all([acc_a, acc_b, conn_pk_b, conv, task, conv_b, task_mismatch])
    db_session.commit()

    contract = _contract(conv, acc_a, [conn_pk_b])
    assert contract["capabilities"]["send_text"] is False
    assert contract["capabilities"]["send_media"] is False

    orch = AccountWorkerOrchestrator()
    r1 = orch.run_account_tick(db_session, account_id=acc_a.id, only_task_id=task.id)
    assert r1["ok"] is False and r1["detail"] == "PANCAKE_CONNECTION_ACCOUNT_MISMATCH"
    r2 = orch.run_account_tick(db_session, account_id=acc_a.id, only_task_id=task_mismatch.id)
    assert r2["ok"] is False and r2["detail"] == "CONVERSATION_ACCOUNT_MISMATCH"
    assert reqs == []
    assert db_session.get(AccountLock, acc_b.id) is None


@pytest.mark.parametrize("pk_mode", ["absent", "disabled"])
def test_healthy_same_account_pancake_to_meta_text_and_image_via_stub_http(
    db_session, monkeypatch, tmp_path, pk_mode: str
) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", tmp_path)
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "")
    monkeypatch.setattr(settings, "r2_public_base_url", "")
    monkeypatch.setattr(settings, "r2_account_id", "")
    monkeypatch.setattr(settings, "r2_bucket_name", "")

    buf = io.BytesIO()
    Image.new("RGB", (6, 6), color=(20, 90, 180)).save(buf, "PNG")
    img_file = tmp_path / "spec_fb.png"
    img_file.write_bytes(buf.getvalue())

    acc = _make_account(f"acc_same_fb_{pk_mode}")
    conns = [
        _make_conn(f"conn_meta_same_{pk_mode}", connector_type="meta_page", account_id=acc.id, external_id="3003", token="tok_meta_ok"),
    ]
    if pk_mode == "disabled":
        conns.append(
            _make_conn(
                f"conn_pk_same_off_{pk_mode}",
                connector_type="pancake_chat",
                account_id=acc.id,
                external_id="3003",
                enabled=False,
                status="DISCONNECTED",
                token="tok_pk_off",
            )
        )
    folder = MediaFolder(id=f"fld_fb_{pk_mode}", name="FB", slug=f"fb-{pk_mode}")
    asset = MediaAsset(
        id=f"ast_fb_{pk_mode}",
        folder_id=folder.id,
        file_name="spec_fb.png",
        mime_type="image/png",
        width=6,
        height=6,
        size_bytes=len(buf.getvalue()),
        sha256_hex="a" * 64,
    )
    conv, task = _make_conv_and_task(
        conv_id=f"c_same_fb_{pk_mode}",
        task_id=f"t_same_fb_{pk_mode}",
        account_id=acc.id,
        ext_thread="pancake:3003:3003_777888",
        extra_payload={"text": f"Chao anh\n[Ảnh đính kèm: Spec](/api/media/files/{asset.id})"},
    )
    db_session.add_all([acc, *conns, folder, conv, task])
    db_session.flush()
    db_session.add(asset)
    db_session.commit()

    contract = _contract(conv, acc, conns)
    assert contract["capabilities"]["send_text"] is True
    assert contract["capabilities"]["send_media"] is True
    assert contract["source_refs"]["provider"] == "meta_page"
    assert contract["source_refs"]["connection_id"] == conns[0].id

    lock_seen: list[str | None] = []
    sent_counter = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal sent_counter
        lk = db_session.get(AccountLock, acc.id)
        lock_seen.append(lk.lock_owner if lk is not None else None)
        assert req.url.host == "graph.facebook.com"
        assert req.url.path.endswith("/3003/messages")
        assert req.url.params.get("access_token") == "tok_meta_ok"
        sent_counter += 1
        return httpx.Response(200, json={"recipient_id": "777888", "message_id": f"mid_same_{sent_counter}"})

    reqs = _install_stub_http(monkeypatch, _handler)
    orch = AccountWorkerOrchestrator()

    # STOP_ALL, stop_flag, PAUSED block both projection and dispatch.
    set_stop_all(db_session, enabled=True, actor="test")
    assert _contract(conv, acc, conns, stopped=True)["capabilities"]["send_text"] is False
    assert orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)["action"] == "SKIPPED_STOP_ALL"
    set_stop_all(db_session, enabled=False, actor="test")

    acc.stop_flag = True
    db_session.commit()
    assert _contract(conv, acc, conns)["capabilities"]["send_text"] is False
    assert orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)["action"] == "SKIPPED_ACCOUNT_INACTIVE"
    acc.stop_flag = False

    acc.status = AccountStatus.PAUSED.value
    db_session.commit()
    assert _contract(conv, acc, conns)["capabilities"]["send_text"] is False
    assert orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)["action"] == "SKIPPED_ACCOUNT_INACTIVE"
    acc.status = AccountStatus.ACTIVE.value
    db_session.commit()
    assert reqs == []

    # Healthy dispatch executes text + multipart image via stub HTTP under acc's own AccountLock.
    res = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)
    assert res["ok"] is True
    assert res["detail"] == "meta_out_mid_same_1"
    assert len(reqs) == 2
    assert len(lock_seen) == 2 and all(owner is not None for owner in lock_seen)
    assert b"777888" in reqs[0].content
    assert b"filedata" in reqs[1].content
    db_session.refresh(task)
    assert task.status == TaskStatus.SUCCEEDED.value


def test_prefers_original_pancake_connector_and_blocks_disconnected_pancake(db_session, monkeypatch) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    acc = _make_account("acc_pref_pk")
    conn_pk = _make_conn("conn_pk_exact_id", connector_type="pancake_chat", account_id=acc.id, external_id="4004", token="tok_pk_4004")
    conn_meta = _make_conn("conn_meta_4004", connector_type="meta_page", account_id=acc.id, external_id="4004", token="tok_meta_4004")
    conv, task = _make_conv_and_task(
        conv_id="c_pref_pk", task_id="t_pref_pk", account_id=acc.id, ext_thread="pancake:4004:4004_123456"
    )
    db_session.add_all([acc, conn_pk, conn_meta, conv, task])
    db_session.commit()

    contract = _contract(conv, acc, [conn_pk, conn_meta])
    assert contract["capabilities"]["send_text"] is True
    assert contract["capabilities"]["send_media"] is False
    assert contract["source_refs"]["provider"] == "pancake_chat"
    assert contract["source_refs"]["connection_id"] == conn_pk.id

    def _handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "pancake.invalid"
        assert req.url.params.get("page_access_token") == "tok_pk_4004"
        return httpx.Response(200, json={"success": True, "id": "pk_m_1"})

    reqs = _install_stub_http(monkeypatch, _handler)
    orch = AccountWorkerOrchestrator()
    res = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)
    assert res["ok"] is True
    assert len(reqs) == 1

    # Enabled same-account Pancake with status != CONNECTED fails closed without falling back to Meta.
    conn_pk.status = "NEEDS_AUTH"
    _, task2 = _make_conv_and_task(
        conv_id="c_pref_pk", task_id="t_pref_pk_2", account_id=acc.id, ext_thread="pancake:4004:4004_123456"
    )
    db_session.add(task2)
    db_session.commit()
    reqs.clear()

    c_blocked = _contract(conv, acc, [conn_pk, conn_meta])
    assert c_blocked["capabilities"]["send_text"] is False
    assert c_blocked["capabilities"]["send_media"] is False
    assert c_blocked["source_refs"]["provider"] == "pancake_chat"

    res2 = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task2.id)
    assert res2["ok"] is False
    assert res2["detail"] == "PANCAKE_CONNECTION_NOT_CONNECTED"
    assert reqs == []
    db_session.refresh(task2)
    assert task2.status == TaskStatus.FAILED.value


@pytest.mark.parametrize(
    ("case_name", "ext_thread", "acc_channel", "conv_channel", "conn_specs", "expected_reason"),
    [
        (
            "ambiguous_pancake",
            "pancake:5005:5005_111",
            ChannelType.FANPAGE.value,
            ChannelType.FANPAGE.value,
            [
                ("pk1", "pancake_chat", "acc_fc", "5005", True, "CONNECTED"),
                ("pk2", "pancake_chat", "acc_fc", "5005", True, "CONNECTED"),
            ],
            "PANCAKE_CONNECTION_AMBIGUOUS",
        ),
        (
            "ambiguous_meta_both_connected",
            "pancake:5005:5005_111",
            ChannelType.FANPAGE.value,
            ChannelType.FANPAGE.value,
            [
                ("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED"),
                ("m2", "meta_page", "acc_fc", "5005", True, "CONNECTED"),
            ],
            "META_FALLBACK_AMBIGUOUS",
        ),
        (
            "ambiguous_meta_mixed_status",
            "pancake:5005:5005_111",
            ChannelType.FANPAGE.value,
            ChannelType.FANPAGE.value,
            [
                ("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED"),
                ("m2", "meta_page", "acc_fc", "5005", True, "NEEDS_AUTH"),
            ],
            "META_FALLBACK_AMBIGUOUS",
        ),
        (
            "disconnected_same_account_meta",
            "pancake:5005:5005_111",
            ChannelType.FANPAGE.value,
            ChannelType.FANPAGE.value,
            [("m1", "meta_page", "acc_fc", "5005", True, "NEEDS_AUTH")],
            "META_FALLBACK_NOT_CONNECTED",
        ),
        (
            "meta_id_matches_ref_but_external_id_differs",
            "pancake:5005:5005_111",
            ChannelType.FANPAGE.value,
            ChannelType.FANPAGE.value,
            [("5005", "meta_page", "acc_fc", "9999", True, "CONNECTED")],
            "META_FALLBACK_PAGE_MISMATCH",
        ),
        ("bad_peer_other_prefix", "pancake:5005:other_111", ChannelType.FANPAGE.value, ChannelType.FANPAGE.value, [("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CONNECTION_UNAVAILABLE"),
        ("bad_peer_alpha", "pancake:5005:5005_abc", ChannelType.FANPAGE.value, ChannelType.FANPAGE.value, [("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CONNECTION_UNAVAILABLE"),
        ("bad_peer_space", "pancake:5005:5005_ 111", ChannelType.FANPAGE.value, ChannelType.FANPAGE.value, [("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CONNECTION_UNAVAILABLE"),
        ("bad_peer_unicode_digits", "pancake:5005:5005_\u00b2\u00b3", ChannelType.FANPAGE.value, ChannelType.FANPAGE.value, [("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CONNECTION_UNAVAILABLE"),
        ("meta_personal_both", "pancake:5005:5005_111", ChannelType.PERSONAL.value, ChannelType.PERSONAL.value, [("m1", "meta_page", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CHANNEL_MISMATCH"),
        ("pancake_personal_both", "pancake:5005:5005_111", ChannelType.PERSONAL.value, ChannelType.PERSONAL.value, [("p1", "pancake_chat", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CHANNEL_MISMATCH"),
        ("pancake_acc_fp_conv_personal", "pancake:5005:5005_111", ChannelType.FANPAGE.value, ChannelType.PERSONAL.value, [("p1", "pancake_chat", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CHANNEL_MISMATCH"),
        ("pancake_acc_personal_conv_fp", "pancake:5005:5005_111", ChannelType.PERSONAL.value, ChannelType.FANPAGE.value, [("p1", "pancake_chat", "acc_fc", "5005", True, "CONNECTED")], "PANCAKE_CHANNEL_MISMATCH"),
    ],
)
def test_fail_closed_projection_and_worker_matrix(
    db_session,
    monkeypatch,
    case_name: str,
    ext_thread: str,
    acc_channel: str,
    conv_channel: str,
    conn_specs: list[tuple[str, str, str, str, bool, str]],
    expected_reason: str,
) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    reqs = _install_stub_http(monkeypatch, lambda r: httpx.Response(200, json={"ok": True, "id": "nope"}))
    acc = _make_account("acc_fc", channel_type=acc_channel)
    conns = [
        _make_conn(cid, connector_type=ctype, account_id=aid, external_id=eid, enabled=en, status=st, token="tok_fc")
        for cid, ctype, aid, eid, en, st in conn_specs
    ]
    conv, task = _make_conv_and_task(
        conv_id=f"c_fc_{case_name}",
        task_id=f"t_fc_{case_name}",
        account_id=acc.id,
        ext_thread=ext_thread,
        channel_type=conv_channel,
    )
    db_session.add_all([acc, *conns, conv, task])
    db_session.commit()

    contract = _contract(conv, acc, conns)
    assert contract["capabilities"]["send_text"] is False
    assert contract["capabilities"]["send_media"] is False

    res = AccountWorkerOrchestrator().run_account_tick(db_session, account_id=acc.id, only_task_id=task.id)
    assert res["ok"] is False
    assert res["detail"] == expected_reason
    assert reqs == []
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED.value


def test_bidirectional_no_transport_substitution_after_uncertain_or_partial_sends(db_session, monkeypatch) -> None:
    """Blocker 3: UNCERTAIN/QUARANTINED_RESTORE/partial sends block BOTH Pancake->Meta and Meta->Pancake."""
    set_stop_all(db_session, enabled=False, actor="test")
    acc = _make_account("acc_nosub")
    conn_pk = _make_conn("conn_pk_ns", connector_type="pancake_chat", account_id=acc.id, external_id="6006", token="tok_pk")
    conn_meta = _make_conn("conn_meta_ns", connector_type="meta_page", account_id=acc.id, external_id="6006", token="tok_meta")
    conv, task_pk = _make_conv_and_task(
        conv_id="c_nosub", task_id="t_nosub_pk", account_id=acc.id, ext_thread="pancake:6006:6006_444555"
    )
    db_session.add_all([acc, conn_pk, conn_meta, conv, task_pk])
    db_session.commit()

    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout after send", request=req)

    reqs = _install_stub_http(monkeypatch, _timeout_handler)
    orch = AccountWorkerOrchestrator()

    # 1. Pancake timeout -> UNCERTAIN, 1 Pancake HTTP call, 0 Meta calls, never retried.
    r_pk = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_pk.id)
    assert r_pk["ok"] is False
    db_session.refresh(task_pk)
    assert task_pk.status == TaskStatus.UNCERTAIN.value
    assert [r.url.host for r in reqs] == ["pancake.invalid"]
    orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_pk.id)
    assert len(reqs) == 1

    # 2. Disable Pancake while Pancake task is UNCERTAIN -> Meta fallback MUST be blocked.
    conn_pk.enabled = False
    _, task_block_meta = _make_conv_and_task(
        conv_id="c_nosub", task_id="t_block_meta", account_id=acc.id, ext_thread="pancake:6006:6006_444555"
    )
    db_session.add(task_block_meta)
    db_session.commit()
    r_bm = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_block_meta.id)
    assert r_bm["ok"] is False and r_bm["detail"] == "NO_TRANSPORT_SUBSTITUTION_AFTER_UNCERTAIN_SEND"
    assert len(reqs) == 1

    # 3. Clear prior uncertainty -> Meta timeout -> UNCERTAIN, 1 Meta HTTP call, never retried.
    task_pk.status = TaskStatus.FAILED.value
    _, task_meta_unc = _make_conv_and_task(
        conv_id="c_nosub", task_id="t_meta_unc", account_id=acc.id, ext_thread="pancake:6006:6006_444555"
    )
    db_session.add(task_meta_unc)
    db_session.commit()
    reqs.clear()
    r_mu = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_meta_unc.id)
    assert r_mu["ok"] is False
    db_session.refresh(task_meta_unc)
    assert task_meta_unc.status == TaskStatus.UNCERTAIN.value
    assert [r.url.host for r in reqs] == ["graph.facebook.com"]
    orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_meta_unc.id)
    assert len(reqs) == 1

    # 4. Re-enable Pancake while Meta task is UNCERTAIN -> Pancake send MUST be blocked.
    conn_pk.enabled = True
    _, task_block_pk = _make_conv_and_task(
        conv_id="c_nosub", task_id="t_block_pk", account_id=acc.id, ext_thread="pancake:6006:6006_444555"
    )
    db_session.add(task_block_pk)
    db_session.commit()
    r_bp = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_block_pk.id)
    assert r_bp["ok"] is False and r_bp["detail"] == "NO_TRANSPORT_SUBSTITUTION_AFTER_UNCERTAIN_SEND"
    assert len(reqs) == 1

    # 5. QUARANTINED_RESTORE also blocks Pancake send.
    task_meta_unc.status = TaskStatus.QUARANTINED_RESTORE.value
    _, task_block_q = _make_conv_and_task(
        conv_id="c_nosub", task_id="t_block_q", account_id=acc.id, ext_thread="pancake:6006:6006_444555"
    )
    db_session.add(task_block_q)
    db_session.commit()
    r_bq = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_block_q.id)
    assert r_bq["ok"] is False and r_bq["detail"] == "NO_TRANSPORT_SUBSTITUTION_AFTER_UNCERTAIN_SEND"
    assert len(reqs) == 1

    # 6. Partial-send metadata blocks BOTH Pancake and Meta routes.
    task_meta_unc.status = TaskStatus.FAILED.value
    _, task_part_pk = _make_conv_and_task(
        conv_id="c_nosub",
        task_id="t_part_pk",
        account_id=acc.id,
        ext_thread="pancake:6006:6006_444555",
        extra_payload={"sent_meta_message_ids": ["sent_1"]},
    )
    db_session.add(task_part_pk)
    db_session.commit()
    r_pp = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_part_pk.id)
    assert r_pp["ok"] is False and r_pp["detail"] == "NO_TRANSPORT_SUBSTITUTION_AFTER_PARTIAL_SEND"

    conn_pk.enabled = False
    _, task_part_meta = _make_conv_and_task(
        conv_id="c_nosub",
        task_id="t_part_meta",
        account_id=acc.id,
        ext_thread="pancake:6006:6006_444555",
        extra_payload={"partial_sent_count": 1},
    )
    db_session.add(task_part_meta)
    db_session.commit()
    r_pm = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_part_meta.id)
    assert r_pm["ok"] is False and r_pm["detail"] == "NO_TRANSPORT_SUBSTITUTION_AFTER_PARTIAL_SEND"
    assert len(reqs) == 1


def test_unrelated_provider_contracts_unchanged() -> None:
    acc_fp = _make_account("acc_fp_u", channel_type=ChannelType.FANPAGE.value)
    acc_zl = _make_account("acc_zl_u", channel_type=ChannelType.ZALO.value)
    acc_tt = _make_account("acc_tt_u", channel_type=ChannelType.TIKTOK.value)
    conns = [
        _make_conn("c_meta", connector_type="meta_page", account_id=acc_fp.id, external_id="pg_u"),
        _make_conn("c_ctdo", connector_type="zalo_ctdozlite", account_id=acc_zl.id, external_id="999001"),
        _make_conn("c_zpers", connector_type="zalo_personal", account_id=acc_zl.id, external_id="888001"),
        _make_conn("c_zoa", connector_type="zalo_oa", account_id=acc_zl.id, external_id="oa_1"),
        _make_conn("c_tt", connector_type="tiktok_business", account_id=acc_tt.id, external_id="tt_1"),
    ]
    c_msg = Conversation(id="u_msg", account_id=acc_fp.id, channel_type=ChannelType.FANPAGE.value, external_thread_id="meta_msg:pg_u:1")
    c_cmt = Conversation(id="u_cmt", account_id=acc_fp.id, channel_type=ChannelType.FANPAGE.value, external_thread_id="meta_cmt:pg_u:p1_c1")
    c_ctdo = Conversation(id="u_ctdo", account_id=acc_zl.id, channel_type=ChannelType.ZALO.value, external_thread_id="zalo:c_ctdo:12345")
    c_zpers = Conversation(id="u_zpers", account_id=acc_zl.id, channel_type=ChannelType.ZALO.value, external_thread_id="zalo:c_zpers:12345")
    c_zoa = Conversation(id="u_zoa", account_id=acc_zl.id, channel_type=ChannelType.ZALO.value, external_thread_id="zalo_oa:oa_1:u1")
    c_tt = Conversation(id="u_tt", account_id=acc_tt.id, channel_type=ChannelType.TIKTOK.value, external_thread_id="tiktok:tt_1:u1")

    assert _contract(c_msg, acc_fp, conns)["capabilities"]["send_media"] is True
    r_cmt = _contract(c_cmt, acc_fp, conns)
    assert r_cmt["capabilities"]["send_text"] is True and r_cmt["capabilities"]["send_media"] is False and r_cmt["capabilities"]["private_reply"] is True
    ctx_ctdo = ConversationContext(conversation_id=c_ctdo.id, peer_kind="PERSON", native_thread_id="12345", provider="ctdozlite")
    r_ctdo = _contract(c_ctdo, acc_zl, conns, ctx=ctx_ctdo)
    assert r_ctdo["capabilities"]["send_text"] is True and r_ctdo["capabilities"]["send_media"] is False
    assert _contract(c_zpers, acc_zl, conns)["capabilities"]["send_media"] is True
    assert _contract(c_zoa, acc_zl, conns)["capabilities"]["send_media"] is True
    assert _contract(c_tt, acc_tt, conns)["capabilities"]["send_text"] is False


@pytest.mark.parametrize(
    "valid_url",
    [
        "/api/media/inbound/inb_0123456789abcdef.jpg",
        "/api/media/inbound/inb_abcdef0123456789.png",
        "/api/media/inbound/inb_0011223344556677.gif",
        "/api/media/inbound/inb_8899aabbccddeeff.webp",
        "https://scontent.xx.fbcdn.net/v/t1.15752-9/photo.jpg?oh=abc&oe=123",
        "https://cdn.citilap.vn:443/assets/a..b.png",
    ],
)
def test_message_semantics_allows_exact_inbound_and_safe_https(db_session, valid_url: str) -> None:
    assert sanitize_message_media_url(valid_url) == valid_url
    cls = classify_message_content({"attachments": [{"type": "image", "url": valid_url}]}, "")
    assert cls["media_urls"] == [valid_url]
    assert cls["content_kind"] == "IMAGE"

    acc = _make_account("acc_sem_ok")
    conv = Conversation(id="c_sem_ok", account_id=acc.id, channel_type=ChannelType.FANPAGE.value, external_thread_id="meta_msg:pg:1")
    msg = Message(
        id=f"m_sem_{abs(hash(valid_url)) % 1000000}",
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        account_id=acc.id,
        external_msg_id=f"ext_{abs(hash(valid_url)) % 1000000}",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="",
    )
    if db_session.get(Account, acc.id) is None:
        db_session.add(acc)
        db_session.flush()
    if db_session.get(Conversation, conv.id) is None:
        db_session.add(conv)
        db_session.flush()
    db_session.add(msg)
    db_session.flush()
    upsert_message_content(db_session, message_id=msg.id, classification=cls)
    db_session.flush()
    stored = db_session.get(MessageContent, msg.id)
    assert stored is not None
    assert json.loads(stored.media_urls_json) == [valid_url]


def test_message_semantics_inbound_shapes_mixed_and_non_image_attachments() -> None:
    p1 = "/api/media/inbound/inb_0123456789abcdef.jpg"
    p2 = "/api/media/inbound/inb_fedcba9876543210.webp"

    assert is_safe_inbound_media_path(p1) is True
    assert classify_message_content({"content": {"url": p1}}, "")["media_urls"] == [p1]
    assert classify_message_content({"imageUrl": p1}, "")["content_kind"] == "IMAGE"
    cls_iu = classify_message_content({"image_url": p1}, "Xem giup em")
    assert cls_iu["content_kind"] == "IMAGE" and cls_iu["media_urls"] == [p1]

    # Pure image lists.
    cls_multi = classify_message_content({"attachments": [{"type": "image", "url": p1}, {"type": "image", "url": p2}]}, "")
    assert cls_multi["content_kind"] == "IMAGE_LIST" and cls_multi["media_urls"] == [p1, p2]
    cls_str = classify_message_content({"attachments": [p1, p2]}, "")
    assert cls_str["content_kind"] == "IMAGE_LIST" and cls_str["media_urls"] == [p1, p2]

    # Bug 6: mixed string & unsafe string attachments must NOT become IMAGE_LIST.
    cls_mix_pdf = classify_message_content(
        {"attachments": ["https://cdn.example.com/a.jpg", "https://cdn.example.com/manual.pdf"]}, ""
    )
    assert cls_mix_pdf["content_kind"] == "MIXED"
    assert cls_mix_pdf["media_urls"] == ["https://cdn.example.com/a.jpg", "https://cdn.example.com/manual.pdf"]

    cls_mix_bad = classify_message_content({"attachments": [p1, "javascript:alert(1)"]}, "")
    assert cls_mix_bad["content_kind"] == "IMAGE"
    assert cls_mix_bad["media_urls"] == [p1]

    cls_mix_dict = classify_message_content(
        {"attachments": [{"type": "image", "url": p1}, {"type": "unknown"}]}, ""
    )
    assert cls_mix_dict["content_kind"] == "MIXED"

    # Non-image HTTPS string attachments retain their type.
    assert classify_message_content({"attachments": ["https://cdn.example.com/manual.pdf"]}, "")["content_kind"] == "FILE"
    assert classify_message_content({"attachments": ["https://cdn.example.com/voice.mp3"]}, "")["content_kind"] == "AUDIO"
    assert classify_message_content({"attachments": ["https://cdn.example.com/clip.mp4"]}, "")["content_kind"] == "VIDEO"

    # Non-str inputs fail closed safely.
    for bad in (None, 123, {}, []):
        assert sanitize_message_media_url(bad) is None  # type: ignore[arg-type]

    # Untrusted customer text MUST NOT inject media_urls.
    cls_text = classify_message_content({}, f"Gui anh {p1}")
    assert cls_text["media_urls"] == [] and cls_text["content_kind"] == "TEXT"


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "/api/media/inbound/../../etc/passwd",
        "/api/media/inbound/..%2fetc/passwd",
        "/api/media/inbound/sub/inb_0123456789abcdef.jpg",
        "/api/media/inbound/inb_0123456789abcdef.jpg?x=1",
        "/api/media/inbound/inb_0123456789abcdef.jpg#frag",
        "/api/media/inbound/inb_0123456789ABCDEF.jpg",
        "/api/media/inbound/inb_0123456789abcdef.svg",
        "/api/media/inbound/inb_0123456789abcde.jpg",
        "/api/media/inbound/inb_0123456789abcdef.jpg\n",
        "/api/media/files/ast_1",
        "/api/settings",
        "/etc/passwd",
        "//evil.com/inb_0123456789abcdef.jpg",
        "https://cdn.example.com/a/../../x.jpg",
        "https://cdn.example.com/%2e%2e/secret.jpg",
        "https://cdn.example.com/%252e%252e/secret.jpg",
        "https://cdn.example.com/%5c..%5csecret.jpg",
        "http://cdn.example.com/a.jpg",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "file:///etc/passwd",
        "https://127.0.0.1/a.jpg",
        "https://127.1/a.jpg",
        "https://0177.0.0.1/a.jpg",
        "https://0x7f.0.0.1/a.jpg",
        "https://10.1/a.jpg",
        "https://169.254.43518/a.jpg",
        "https://2130706433/a.jpg",
        "https://0x7f000001/a.jpg",
        "https://[::1]/a.jpg",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/a.jpg",
        "https://localhost/a.jpg",
        "https://localhost.localdomain/a.jpg",
        "https://intranet/a.jpg",
        "https://host.local/a.jpg",
        "https://host.lan/a.jpg",
        "https://host.home.arpa/a.jpg",
        "https://svc.internal/a.jpg",
        "https://user:pass@cdn.example.com/a.jpg",
        "https://@cdn.example.com/a.jpg",
        "https://:@cdn.example.com/a.jpg",
        "https://cdn.example.com:abc/a.jpg",
        "https://cdn.example.com:99999/a.jpg",
        "https://cdn.example.com:/a.jpg",
        "https://cdn.example.com:8443/a.jpg",
        "https://cdn.example.com:80/a.jpg",
    ],
)
def test_message_semantics_rejects_unsafe_traversal_and_ssrf_urls(unsafe_url: str) -> None:
    assert sanitize_message_media_url(unsafe_url) is None
    cls = classify_message_content({"attachments": [{"type": "image", "url": unsafe_url}]}, "")
    assert cls["media_urls"] == []
