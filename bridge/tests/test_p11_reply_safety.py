"""P1.1 reply safety offline backend + headless Chromium regressions.

Covers:
1. Shared fresh-row outbound quote validation (`resolve_outbound_quote_target`) on both
   Bridge API endpoints:
   - `POST /api/chat/{conversation_id}/human-reply`
   - `POST /api/desk/v1/threads/{conversation_id}/send`
   Rejects recalled/vanished/undone/msgType/timestamped aliases, stale identity-map rows,
   invalid/blank IDs, non-numeric external IDs, foreign thread/account rows, existing IMAGE
   contract, unsupported ctdozlite quotes, lost view/send ACL, assignment conflict, CSRF,
   and STOP_ALL with zero DB side effects on rejection.
2. Web `/inbox` `activeReplyTo` lifecycle in deterministic isolated mocked Chromium:
   - Fresh parent edit and ACL phone-masking update preview live while preserving draft
   - Fresh parent recall (including alias/timestamped metadata) invalidates preview, purges
     stale text, disables Send, blocks silent unquoted send, preserves unsent text draft,
     and allows explicit cancel
   - Stale-race POST 422 invalidates preview, preserves draft, blocks silent unquoted resend
   - Authoritative background poll 401/403/404 closes lightbox, aborts in-flight copy/media,
     clears reply preview, preserves 401 full purge vs 403 scoped clear vs 404 draft retention,
     with zero mark-read and zero implicit send
   - Non-current stale thread poll 403 does not clobber active thread lightbox/preview/draft
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select, text
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.api.auth import (
    CSRF_COOKIE_NAME,
    SALE_SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_sale_session_cookie_value,
)
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    create_desk_user,
    issue_desk_session_token,
    update_desk_user_policy,
)
from app.core.engine import set_stop_all
from app.core.message_parity import resolve_outbound_quote_target
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    SenderOrigin,
    SyncState,
    Task,
)

STATIC = Path(__file__).parents[1] / "app/web/static"
ORIGIN = "https://inbox.test"
BASE_STAMP = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)

# Minimal valid 1x1 PNG (67 bytes) for synthetic local media tests.
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)

MOCK_REPLY_SAFETY_INIT_SCRIPT = """
// Trigger polls explicitly via visibilitychange so a timer never wins the POST race.
const nativeInterval = window.setInterval.bind(window);
window.setInterval = (fn, delay, ...args) => delay === 2500 ? 0 : nativeInterval(fn, delay, ...args);
window.__copiedTexts = [];
window.__copiedBlobs = [];
window.__fetchLog = [];
window.__abortedUrls = [];
window.__gatedResolvers = {};
Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: {
        writeText: async (text) => {
            window.__copiedTexts.push(String(text));
        },
        write: async (items) => {
            window.__copiedBlobs.push(items ? items.length : 0);
        },
    },
});
const __origFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const method = ((init && init.method) || 'GET').toUpperCase();
    window.__fetchLog.push({ url, method });
    const sig = init && init.signal;
    if (sig && typeof sig.addEventListener === 'function') {
        sig.addEventListener('abort', () => {
            window.__abortedUrls.push(url);
        }, { once: true });
    }
    if (window.__gateSubstring && url.includes(window.__gateSubstring)) {
        const key = window.__gateSubstring;
        window.__gateSubstring = '';
        const ignoreAbort = Boolean(window.__deliverStalePoll);
        return await new Promise((resolve, reject) => {
            const onAbort = () => {
                const err = new DOMException('Aborted', 'AbortError');
                reject(err);
            };
            if (sig && sig.aborted) {
                onAbort();
                return;
            }
            if (sig && !ignoreAbort) sig.addEventListener('abort', onAbort, { once: true });
            window.__gatedResolvers[key] = async (overrideResp) => {
                if (sig && sig.aborted && !ignoreAbort) return;
                if (overrideResp) {
                    resolve(new Response(JSON.stringify(overrideResp.body || {}), {
                        status: overrideResp.status || 200,
                        headers: { 'Content-Type': 'application/json' },
                    }));
                    return;
                }
                try {
                    resolve(await __origFetch(input, { ...(init || {}), signal: sig }));
                } catch (e) {
                    reject(e);
                }
            };
        });
    }
    return __origFetch(input, init);
};
"""


def _chromium_executable() -> str | None:
    env_path = os.environ.get("P03_CHROMIUM_PATH")
    if env_path and Path(env_path).exists():
        return env_path
    for cand in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(cand).exists():
            return cand
    return None


def _seed_zalo_conv(
    db,
    suffix: str,
    *,
    connector_type: str = "zalo_personal",
    account_id: str | None = None,
) -> tuple[Account, Conversation, ExternalConnection]:
    acc_id = account_id or f"acc_rs_{suffix}"
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(id=acc_id, name=f"Zalo Sale {suffix}", channel_type=ChannelType.ZALO.value)
        db.add(acc)
        db.flush()
    conn = ExternalConnection(
        id=f"conn_rs_{suffix}",
        label=f"Zalo Conn {suffix}",
        connector_type=connector_type,
        external_id=f"zext_{suffix}",
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
    )
    conv = Conversation(
        id=f"conv_rs_{suffix}",
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:peer_{suffix}",
        customer_name=f"Khách {suffix}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
    )
    db.add_all([conn, conv])
    db.flush()
    db.add(ConversationInboxState(conversation_id=conv.id, is_unread=True, unread_count=2))
    db.flush()
    return acc, conv, conn


def _add_zalo_msg(
    db,
    conv: Conversation,
    *,
    msg_id: str,
    ext_id: str,
    text_body: str,
    content_kind: str = "TEXT",
    metadata: dict | None = None,
    created_at: datetime | None = None,
    sender_origin: str = SenderOrigin.CUSTOMER.value,
    account_id: str | None = None,
) -> tuple[Message, MessageContent]:
    m = Message(
        id=msg_id,
        account_id=account_id or conv.account_id,
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        external_msg_id=ext_id,
        sender_origin=sender_origin,
        content_text=text_body,
        created_at=created_at or BASE_STAMP,
    )
    mc = MessageContent(
        message_id=msg_id,
        content_kind=content_kind,
        caption_text=text_body,
        metadata_json=json.dumps(metadata or {}, ensure_ascii=False),
    )
    db.add_all([m, mc])
    db.flush()
    return m, mc


def _csrf_cookie_and_token(api_client) -> str:
    token = issue_csrf_token(settings.admin_api_token)
    api_client.cookies.set(CSRF_COOKIE_NAME, token)
    return token


def _counts(db, conv_id: str) -> tuple[int, int, int, int]:
    msg_n = db.scalar(select(func.count(Message.id)).where(Message.conversation_id == conv_id)) or 0
    mc_n = db.scalar(select(func.count(MessageContent.message_id))) or 0
    task_n = db.scalar(select(func.count(Task.id)).where(Task.conversation_id == conv_id)) or 0
    conv = db.get(Conversation, conv_id, populate_existing=True)
    ctx_v = int(conv.context_version or 0) if conv else -1
    return int(msg_n), int(mc_n), int(task_n), ctx_v


RECALLED_METADATA_CASES = [
    ("is_recalled_bool", "TEXT", {"is_recalled": True}),
    ("isRecalled_camel", "TEXT", {"isRecalled": True}),
    ("recalled_bool", "TEXT", {"recalled": True}),
    ("vanished_bool", "TEXT", {"vanished": True}),
    ("is_undo_bool", "TEXT", {"is_undo": True}),
    ("undone_bool", "TEXT", {"undone": True}),
    ("msgType_chat_undo", "TEXT", {"msgType": "chat.undo"}),
    ("msg_type_undo", "TEXT", {"msg_type": "undo"}),
    ("msgType_recall", "TEXT", {"msgType": "recall"}),
    ("msg_type_chat_recall", "TEXT", {"msg_type": "chat.recall"}),
    ("recalled_at_int", "TEXT", {"recalled_at": 1735000000}),
    ("recalledAt_iso", "TEXT", {"recalledAt": "2026-12-29T01:00:00Z"}),
    ("undone_at_int", "TEXT", {"undone_at": 1735000001}),
    ("undoneAt_int", "TEXT", {"undoneAt": 1735000002}),
    ("vanished_at_int", "TEXT", {"vanished_at": 1735000003}),
    ("vanishedAt_int", "TEXT", {"vanishedAt": 1735000004}),
    ("content_kind_recalled", "RECALLED", {}),
]


@pytest.mark.parametrize(("case_name", "kind", "meta"), RECALLED_METADATA_CASES)
def test_p11_reply_rejects_recalled_aliases_and_timestamps_both_endpoints(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
    case_name,
    kind,
    meta,
):
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    _, conv, _ = _seed_zalo_conv(db_session, f"rec_{case_name}")
    parent, _ = _add_zalo_msg(
        db_session,
        conv,
        msg_id=f"m_rec_{case_name}",
        ext_id="9001001",
        text_body="Tin gốc sắp thu hồi",
        content_kind=kind,
        metadata=meta,
    )
    db_session.commit()
    before = _counts(db_session, conv.id)

    csrf = _csrf_cookie_and_token(api_client)
    r_ops = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        headers=admin_headers,
        data={
            "csrf_token": csrf,
            "reply_text": "Trả lời tin đã thu hồi",
            "reply_to_id": parent.id,
        },
    )
    assert r_ops.status_code == 422, (case_name, r_ops.status_code, r_ops.text)
    assert _counts(db_session, conv.id) == before

    r_desk = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={
            "text": "Trả lời tin đã thu hồi",
            "reply_to_id": parent.id,
            "client_request_id": f"req_{case_name}",
        },
    )
    assert r_desk.status_code == 422, (case_name, r_desk.status_code, r_desk.text)
    assert _counts(db_session, conv.id) == before


@pytest.mark.parametrize("client", ["desk", "web"])
@pytest.mark.parametrize("change", ["recall", "after_auth", "changed_id", "missing", "valid", "legacy", "relay"])
def test_p11_queued_quote(client, change, api_client, admin_headers, db_session, monkeypatch):
    from app.core.models import OutboundDispatch
    from app.core.worker import AccountWorkerOrchestrator

    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    monkeypatch.setattr("app.api.routes_ops.is_connector_outbound_target", lambda *_a, **_kw: False)
    acc, conv, _ = _seed_zalo_conv(db_session, "queue")
    parent, meta = _add_zalo_msg(db_session, conv, msg_id="original", ext_id="90122", text_body="Gốc")
    db_session.commit()
    calls = []

    def send(*args, **kwargs):
        calls.append(kwargs)
        return {"ok": True, "message_id": "90123", "msg_id": "90123", "external_msg_id": "90123"}

    monkeypatch.setattr("app.connectors.zalo_mcp.zalo_send_message", send)
    if client == "desk":
        res = api_client.post(f"/api/desk/v1/threads/{conv.id}/send", headers=admin_headers,
                              json={"text": "Trả lời", "reply_to_id": parent.id, "client_request_id": "queue_1"})
    else:
        res = api_client.post(f"/api/chat/{conv.id}/human-reply", headers={**admin_headers, "Accept": "application/json"},
                              data={"csrf_token": _csrf_cookie_and_token(api_client),
                                    "reply_text": "Trả lời", "reply_to_id": parent.id})
    assert res.status_code == 200 and not calls
    task = db_session.query(Task).filter_by(conversation_id=conv.id).one()
    payload = json.loads(task.payload_json)
    assert payload["desk_reply_id"] == parent.id
    if change == "relay":
        from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task

        owner = "desk_relay:test"
        lock = acquire_account_lock(db_session, acc.id, owner)
        assert lock is not None
        lease = lease_next_task(db_session, acc.id, owner, only_task_id=task.id)
        assert lease is not None
        assert authorize_dispatch(db_session, task.id, owner, lease.lease_generation, lock.lock_generation) == (
            False, "QUOTE_UNSUPPORTED_BY_RELAY",
        )
        db_session.refresh(task)
        assert task.status == "CANCELLED_STALE" and not calls
        assert db_session.query(OutboundDispatch).filter_by(task_id=task.id).one().delivery_status == "cancelled"
        return
    worker = AccountWorkerOrchestrator()

    def recall():
        db_session.execute(text("UPDATE message_contents SET metadata_json=:info WHERE message_id=:id"),
                           {"info": '{"vanished":true}', "id": parent.id})
        db_session.commit()

    if change == "recall":
        recall()
    elif change == "after_auth":
        from app.core import worker as worker_module

        authorize = worker_module.authorize_dispatch

        def late(*args, **kwargs):
            result = authorize(*args, **kwargs)
            assert result[0]
            recall()
            return result

        monkeypatch.setattr(worker_module, "authorize_dispatch", late)
    elif change == "missing":
        db_session.delete(meta)
    elif change == "changed_id":
        parent.external_msg_id = "90124"
    elif change == "legacy":
        del payload["desk_reply_id"]
        task.payload_json = json.dumps(payload)
    db_session.commit()
    worker.run_account_tick(db_session, account_id=acc.id)
    db_session.refresh(task)
    dispatch = db_session.query(OutboundDispatch).filter_by(task_id=task.id).one()
    if change in ("valid", "legacy"):
        assert task.status == "SUCCEEDED", task.error_message
        assert [c["reply_to"] for c in calls] == ["90122"]
    else:
        assert not calls
        assert task.error_message == "QUOTE_TARGET_CHANGED"
        assert task.status == ("FAILED" if change == "after_auth" else "CANCELLED_STALE")
        assert dispatch.delivery_status in ("cancelled", "failed")
        worker.run_account_tick(db_session, account_id=acc.id)
        assert not calls


def test_p11_reply_fresh_row_check_and_valid_text_control_both_endpoints(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
):
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    _, conv, _ = _seed_zalo_conv(db_session, "fresh_ctrl")
    parent_stale, _ = _add_zalo_msg(
        db_session,
        conv,
        msg_id="m_stale_parent",
        ext_id="9002001",
        text_body="Tin còn sống lúc đầu",
    )
    parent_valid, _ = _add_zalo_msg(
        db_session,
        conv,
        msg_id="m_valid_parent",
        ext_id="9002002",
        text_body="Tin hợp lệ bình thường",
        created_at=BASE_STAMP + timedelta(seconds=10),
    )
    db_session.commit()

    # Load into identity map first so SQLAlchemy has stale cached ORM state.
    assert resolve_outbound_quote_target(db_session, conv=conv, reply_to_id=parent_stale.id) is not None

    # Mutate DB directly via raw SQL (bypassing ORM identity map).
    db_session.execute(
        text("UPDATE message_contents SET metadata_json = :mj WHERE message_id = :mid"),
        {"mj": json.dumps({"vanished": True, "vanished_at": 1735009999}), "mid": parent_stale.id},
    )
    db_session.commit()

    # Shared predicate MUST refresh from DB (`populate_existing=True`) and fail closed.
    assert resolve_outbound_quote_target(db_session, conv=conv, reply_to_id=parent_stale.id) is None

    before_reject = _counts(db_session, conv.id)
    csrf = _csrf_cookie_and_token(api_client)
    r_ops_stale = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        headers=admin_headers,
        data={"csrf_token": csrf, "reply_text": "Quote stale", "reply_to_id": parent_stale.id},
    )
    assert r_ops_stale.status_code == 422
    assert _counts(db_session, conv.id) == before_reject

    # Normal valid TEXT control succeeds on Desk REST endpoint (queued offline, no live connector send).
    r_desk_ok = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={
            "text": "Dạ máy này còn hàng ạ",
            "reply_to_id": parent_valid.id,
            "client_request_id": "req_valid_ctrl_1",
        },
    )
    assert r_desk_ok.status_code == 200, r_desk_ok.text
    desk_body = r_desk_ok.json()
    task_id = desk_body.get("task_id") or desk_body.get("created_task_id")
    assert task_id
    tsk = db_session.get(Task, task_id, populate_existing=True)
    assert tsk is not None
    payload_dict = json.loads(tsk.payload_json or "{}")
    assert payload_dict.get("zalo_reply_to") == parent_valid.external_msg_id

    # Mark first task DONE so ensure_no_unresolved_transport_send allows the second control on Ops endpoint.
    tsk.status = "DONE"
    db_session.commit()

    # Stub connector dispatch on Ops endpoint so no external call happens even under ai_provider_mode="9router".
    monkeypatch.setattr("app.api.routes_ops.is_connector_outbound_target", lambda *_a, **_kw: False)
    r_ops_ok = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        headers={**admin_headers, "Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "reply_text": "Dạ em gửi báo giá ạ",
            "reply_to_id": f" {parent_valid.id} ",
        },
    )
    assert r_ops_ok.status_code == 200, r_ops_ok.text
    ops_body = r_ops_ok.json()
    assert ops_body.get("ok") is True
    ops_tasks = list(
        db_session.scalars(
            select(Task).where(Task.conversation_id == conv.id, Task.id != tsk.id)
        ).all()
    )
    assert len(ops_tasks) == 1
    ops_payload = json.loads(ops_tasks[0].payload_json or "{}")
    assert ops_payload.get("zalo_reply_to") == parent_valid.external_msg_id


def test_p11_reply_fail_closed_invalid_foreign_image_ctdozlite_acl_assignment_stopall_csrf(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
):
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    acc1, conv1, _ = _seed_zalo_conv(db_session, "fc1")
    acc2, conv2, _ = _seed_zalo_conv(db_session, "fc2")
    _, conv_same_acc, _ = _seed_zalo_conv(db_session, "fc1_other", account_id=acc1.id)
    _, conv_ctdo, _ = _seed_zalo_conv(db_session, "fc_ctdo", connector_type="zalo_ctdozlite")

    m_valid, _ = _add_zalo_msg(db_session, conv1, msg_id="m_fc_valid", ext_id="9003001", text_body="Hợp lệ")
    m_non_num, _ = _add_zalo_msg(db_session, conv1, msg_id="m_fc_nonnum", ext_id="ext_abc", text_body="Non numeric")
    m_image, _ = _add_zalo_msg(
        db_session,
        conv1,
        msg_id="m_fc_img",
        ext_id="9003002",
        text_body="[Ảnh đính kèm: test](/api/media/files/med_1)",
        content_kind="IMAGE",
    )
    m_foreign_conv, _ = _add_zalo_msg(
        db_session, conv_same_acc, msg_id="m_fc_other_conv", ext_id="9003003", text_body="Thread khác"
    )
    m_foreign_acc, _ = _add_zalo_msg(
        db_session, conv2, msg_id="m_fc_other_acc", ext_id="9003004", text_body="Account khác"
    )
    m_ctdo, _ = _add_zalo_msg(
        db_session, conv_ctdo, msg_id="m_fc_ctdo", ext_id="9003005", text_body="ctdozlite msg"
    )
    db_session.commit()

    csrf = _csrf_cookie_and_token(api_client)
    before1 = _counts(db_session, conv1.id)
    for bad_id in ("missing_id_xyz", "   ", m_non_num.id, m_image.id, m_foreign_conv.id, m_foreign_acc.id):
        r_ops = api_client.post(
            f"/api/chat/{conv1.id}/human-reply",
            headers=admin_headers,
            data={"csrf_token": csrf, "reply_text": "Test", "reply_to_id": bad_id},
        )
        assert r_ops.status_code == 422, (bad_id, r_ops.status_code, r_ops.text)
        r_desk = api_client.post(
            f"/api/desk/v1/threads/{conv1.id}/send",
            headers=admin_headers,
            json={"text": "Test", "reply_to_id": bad_id, "client_request_id": f"bad_{bad_id.strip() or 'blank'}"},
        )
        assert r_desk.status_code == 422, (bad_id, r_desk.status_code, r_desk.text)
    assert _counts(db_session, conv1.id) == before1

    # ctdozlite outbound quote stays disabled (422) with zero side effects.
    before_ctdo = _counts(db_session, conv_ctdo.id)
    assert api_client.post(
        f"/api/chat/{conv_ctdo.id}/human-reply",
        headers=admin_headers,
        data={"csrf_token": csrf, "reply_text": "Quote ctdo", "reply_to_id": m_ctdo.id},
    ).status_code == 422
    assert api_client.post(
        f"/api/desk/v1/threads/{conv_ctdo.id}/send",
        headers=admin_headers,
        json={"text": "Quote ctdo", "reply_to_id": m_ctdo.id, "client_request_id": "req_ctdo_q"},
    ).status_code == 422
    assert _counts(db_session, conv_ctdo.id) == before_ctdo

    # CSRF failure on Web endpoint (403), zero side effects.
    assert api_client.post(
        f"/api/chat/{conv1.id}/human-reply",
        headers=admin_headers,
        data={"csrf_token": "wrong_csrf", "reply_text": "Test", "reply_to_id": m_valid.id},
    ).status_code == 403
    assert _counts(db_session, conv1.id) == before1

    # Lost view/account ACL and lost send permission for SALE user (403), zero side effects.
    sale_no_acc, _, _ = create_desk_user(db_session, username="sale_rs_noacc", display_name="Sale NoAcc", role="SALE")
    update_desk_user_policy(
        db_session,
        sale_no_acc.id,
        allowed_account_ids=[acc2.id],
        permissions={"view": True, "send": True, "view_phone": True, "read_attachments": True},
    )
    sess_no_acc, tok_no_acc = issue_desk_session_token(db_session, user_id=sale_no_acc.id, device_label="desk", commit=False)
    sale_no_send, _, _ = create_desk_user(db_session, username="sale_rs_nosend", display_name="Sale NoSend", role="SALE")
    update_desk_user_policy(
        db_session,
        sale_no_send.id,
        allowed_account_ids=[acc1.id],
        permissions={"view": True, "send": False, "view_phone": True, "read_attachments": True},
    )
    sess_no_send, tok_no_send = issue_desk_session_token(db_session, user_id=sale_no_send.id, device_label="desk", commit=False)
    sale_other, _, _ = create_desk_user(db_session, username="sale_rs_other", display_name="Sale Other", role="SALE")
    update_desk_user_policy(
        db_session,
        sale_other.id,
        allowed_account_ids=[acc1.id],
        permissions={"view": True, "send": True, "view_phone": True, "read_attachments": True},
    )
    sess_other, tok_other = issue_desk_session_token(db_session, user_id=sale_other.id, device_label="desk", commit=False)
    db_session.commit()

    def web_headers(session):
        cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
        return {"Cookie": f"{SALE_SESSION_COOKIE_NAME}={cookie}; {CSRF_COOKIE_NAME}={csrf}"}

    for tok, sess in ((tok_no_acc, sess_no_acc), (tok_no_send, sess_no_send)):
        h = {"Authorization": f"Bearer {tok}"}
        assert api_client.post(
            f"/api/desk/v1/threads/{conv1.id}/send",
            headers=h,
            json={"text": "Denied", "reply_to_id": m_valid.id, "client_request_id": f"den_{tok[:6]}"},
        ).status_code == 403
        assert api_client.post(
            f"/api/chat/{conv1.id}/human-reply",
            headers=web_headers(sess),
            data={"csrf_token": csrf, "reply_text": "Denied", "reply_to_id": m_valid.id},
        ).status_code == 403
    assert _counts(db_session, conv1.id) == before1

    # Assignment conflict on HUMAN_ACTIVE (409), zero side effects.
    db_session.add(
        ConversationAssignment(
            conversation_id=conv1.id,
            assigned_user_id=sale_no_send.id,
        )
    )
    db_session.commit()
    h_other = {"Authorization": f"Bearer {tok_other}"}
    assert api_client.post(
        f"/api/desk/v1/threads/{conv1.id}/send",
        headers=h_other,
        json={"text": "Conflict", "reply_to_id": m_valid.id, "client_request_id": "req_asgn_conf"},
    ).status_code == 409
    assert api_client.post(
        f"/api/chat/{conv1.id}/human-reply",
        headers=web_headers(sess_other),
        data={"csrf_token": csrf, "reply_text": "Conflict", "reply_to_id": m_valid.id},
    ).status_code == 409
    assert _counts(db_session, conv1.id) == before1

    # STOP_ALL honored on Desk endpoint (fails closed before enqueue).
    set_stop_all(db_session, True)
    db_session.commit()
    r_stop = api_client.post(
        f"/api/desk/v1/threads/{conv1.id}/send",
        headers=admin_headers,
        json={"text": "StopAll", "reply_to_id": m_valid.id, "client_request_id": "req_stop_all"},
    )
    assert r_stop.status_code in (409, 423), (r_stop.status_code, r_stop.text)
    assert _counts(db_session, conv1.id) == before1
    set_stop_all(db_session, False)
    db_session.commit()


def _mount_inbox_routes(
    page,
    api_client,
    headers: dict[str, str],
    *,
    cookies: dict[str, str] | None = None,
    override_handler=None,
):
    """Route all same-origin requests to TestClient; abort any external network request."""
    def handle(route):
        url = route.request.url
        parsed = urlsplit(url)
        if f"{parsed.scheme}://{parsed.netloc}" != ORIGIN:
            return route.abort()
        path = parsed.path
        if route.request.resource_type == "eventsource":
            return route.fulfill(status=204)
        if path.startswith("/static/"):
            fp = STATIC / path.removeprefix("/static/")
            if fp.exists():
                ctype = (
                    "application/javascript; charset=utf-8"
                    if fp.suffix == ".js"
                    else "text/css; charset=utf-8"
                    if fp.suffix == ".css"
                    else "application/octet-stream"
                )
                return route.fulfill(status=200, body=fp.read_bytes(), content_type=ctype)
            return route.fulfill(status=404, body=b"Not Found", content_type="text/plain")
        if override_handler is not None:
            over = override_handler(route.request, path, parsed.query)
            if over is not None:
                status, body, ctype = over
                return route.fulfill(status=status, body=body, content_type=ctype)
        if path not in {"/inbox", "/api/inbox/live", "/api/inbox/conversations-live"} and not (
            path.startswith("/api/chat/") and ("/messages" in path or path.endswith("/human-reply"))
        ):
            return route.fulfill(status=204)
        method = route.request.method.upper()
        req_headers = dict(headers)
        for k in ("content-type", "accept"):
            v = route.request.headers.get(k)
            if v:
                req_headers[k] = v
        if cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        target = f"{path}?{parsed.query}" if parsed.query else path
        if method == "GET":
            res = api_client.get(target, headers=req_headers)
        elif method == "POST":
            res = api_client.post(target, headers=req_headers, content=route.request.post_data_buffer or b"")
        else:
            res = api_client.request(method, target, headers=req_headers)
        return route.fulfill(
            status=res.status_code,
            body=res.content,
            content_type=res.headers.get("content-type", "application/json"),
        )

    page.route("**/*", handle)


def test_p11_reply_web_browser_active_reply_reconciles_edit_mask_recall_and_blocks_silent_unquoted_send(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
):
    exe = _chromium_executable()
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")

    acc, conv, _ = _seed_zalo_conv(db_session, "br_reconcile")
    parent, parent_mc = _add_zalo_msg(
        db_session,
        conv,
        msg_id="m_br_parent",
        ext_id="9101001",
        text_body="Giá 10tr gọi 0901234567",
    )
    sale, _, _ = create_desk_user(db_session, username="sale_br_rec", display_name="Sale Rec", role="SALE")
    update_desk_user_policy(
        db_session,
        sale.id,
        allowed_account_ids=[acc.id],
        permissions={"view": True, "send": True, "view_phone": True, "read_attachments": True},
    )
    sale_sess, _ = issue_desk_session_token(db_session, user_id=sale.id, device_label="web", commit=False)
    db_session.commit()

    csrf_tok = issue_csrf_token(settings.admin_api_token)
    sale_cookie = issue_sale_session_cookie_value(sale_sess.id, settings.admin_api_token)
    cookies = {SALE_SESSION_COOKIE_NAME: sale_cookie, CSRF_COOKIE_NAME: csrf_tok}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=exe, headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(6000)
        page.add_init_script(MOCK_REPLY_SAFETY_INIT_SCRIPT)
        _mount_inbox_routes(page, api_client, {}, cookies=cookies)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}", wait_until="domcontentloaded")
        reply_btn = page.locator(f'[data-pk-native-quote="{parent.id}"]')
        expect(reply_btn).to_be_visible(timeout=10000)

        # Select reply target and type an unsent draft.
        reply_btn.click()
        expect(page.locator("#pk-reply-preview-bar")).to_be_visible()
        expect(page.locator("#pk-reply-to-id")).to_have_value(parent.id)
        expect(page.locator("#pk-reply-preview-excerpt")).to_contain_text("Giá 10tr gọi 0901234567")

        draft_text = "Dạ em chốt đơn cho anh ạ"
        page.locator("#pk-live-reply-input").fill(draft_text)

        # 1. Fresh parent EDIT updates excerpt live while preserving draft.
        parent.content_text = "Giá 11tr gọi 0901234567"
        parent_mc.metadata_json = json.dumps({"is_edited": True, "edited_at": 1735001000})
        db_session.commit()

        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("#pk-reply-preview-excerpt")).to_contain_text("Giá 11tr gọi 0901234567", timeout=8000)
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)

        # 2. Fresh parent MASK (view_phone revoked) updates excerpt live with masked phone.
        update_desk_user_policy(
            db_session,
            sale.id,
            allowed_account_ids=[acc.id],
            permissions={"view": True, "send": True, "view_phone": False, "read_attachments": True},
        )
        db_session.commit()

        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("#pk-reply-preview-excerpt")).not_to_contain_text("0901234567", timeout=8000)
        expect(page.locator("#pk-reply-preview-excerpt")).to_contain_text("Giá 11tr")
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)

        # 3. Fresh parent RECALL (vanished alias + timestamp) invalidates preview, purges stale text,
        # disables Send, blocks silent unquoted send on Enter/submit, and preserves ordinary draft.
        parent_mc.metadata_json = json.dumps({"vanished": True, "vanished_at": 1735002000})
        db_session.commit()

        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        bar = page.locator("#pk-reply-preview-bar")
        expect(bar).to_be_visible(timeout=8000)
        expect(bar).to_have_attribute("data-reply-invalid", "1")
        expect(page.locator("#pk-reply-to-id")).to_have_value("")
        expect(page.locator("#pk-reply-preview-excerpt")).not_to_contain_text("Giá 11tr")
        expect(page.locator("#pk-live-send-btn")).to_be_disabled()
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)

        # Attempt Enter + direct form dispatch -> MUST NOT send silently unquoted!
        page.locator("#pk-live-reply-input").press("Enter")
        page.evaluate(
            "() => document.getElementById('pk-live-reply-form')?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))"
        )
        page.wait_for_timeout(250)
        fetches = page.evaluate("() => window.__fetchLog")
        assert not any("/human-reply" in f["url"] for f in fetches), fetches
        assert not any("/mark-read" in f["url"] for f in fetches), fetches
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)

        # 4. Explicit cancel clears invalidation banner and re-enables normal send while keeping draft.
        page.locator("#pk-reply-preview-cancel").click()
        expect(bar).to_be_hidden()
        expect(page.locator("#pk-live-send-btn")).to_be_enabled()
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)

        browser.close()


def test_p11_reply_web_browser_stale_post_422_invalidates_and_preserves_draft(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
):
    exe = _chromium_executable()
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")

    _, conv, _ = _seed_zalo_conv(db_session, "br_race422")
    parent, parent_mc = _add_zalo_msg(
        db_session,
        conv,
        msg_id="m_br_race422",
        ext_id="9102001",
        text_body="Tin sắp thu hồi ngay trước khi bấm gửi",
    )
    db_session.commit()
    csrf_tok = issue_csrf_token(settings.admin_api_token)
    cookies = {CSRF_COOKIE_NAME: csrf_tok}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=exe, headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(6000)
        page.add_init_script(MOCK_REPLY_SAFETY_INIT_SCRIPT)
        _mount_inbox_routes(page, api_client, admin_headers, cookies=cookies)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}", wait_until="domcontentloaded")
        reply_btn = page.locator(f'[data-pk-native-quote="{parent.id}"]')
        expect(reply_btn).to_be_visible(timeout=10000)
        reply_btn.click()

        draft_text = "Chốt đơn máy này nhé"
        page.locator("#pk-live-reply-input").fill(draft_text)

        # Mutate parent to recalled (undone alias) in DB BEFORE user clicks Send (no poll yet).
        parent_mc.metadata_json = json.dumps({"undone": True})
        db_session.commit()
        before = _counts(db_session, conv.id)

        with page.expect_response(lambda response: response.url.endswith("/human-reply")) as reply:
            page.locator("#pk-live-send-btn").click()
        assert reply.value.status == 422

        bar = page.locator("#pk-reply-preview-bar")
        expect(bar).to_have_attribute("data-reply-invalid", "1", timeout=8000)
        expect(page.locator("#pk-reply-to-id")).to_have_value("")
        expect(page.locator("#pk-reply-preview-excerpt")).not_to_contain_text("Tin sắp thu hồi")
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)
        expect(page.locator("#pk-live-send-btn")).to_be_disabled()
        assert _counts(db_session, conv.id) == before

        # Second submit attempt MUST NOT issue another POST /human-reply.
        count_before_second = page.evaluate(
            "() => window.__fetchLog.filter((f) => f.url.includes('/human-reply')).length"
        )
        assert count_before_second == 1
        page.locator("#pk-live-reply-input").press("Enter")
        page.wait_for_timeout(200)
        count_after_second = page.evaluate(
            "() => window.__fetchLog.filter((f) => f.url.includes('/human-reply')).length"
        )
        assert count_after_second == 1

        browser.close()


@pytest.mark.parametrize("poll_status", [401, 403, 404])
def test_p11_reply_web_browser_background_poll_loss_closes_lightbox_aborts_copy_and_clears_preview(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
    poll_status,
):
    exe = _chromium_executable()
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")

    _, conv, _ = _seed_zalo_conv(db_session, f"br_poll_{poll_status}")
    media_url = f"/api/media/files/med_rs_{poll_status}"

    m_txt, _ = _add_zalo_msg(
        db_session,
        conv,
        msg_id=f"m_poll_txt_{poll_status}",
        ext_id="9103001",
        text_body="Tin gốc sẽ bị thu hồi quyền",
    )
    m_img, _ = _add_zalo_msg(
        db_session,
        conv,
        msg_id=f"m_poll_img_{poll_status}",
        ext_id="9103002",
        text_body=f"[Ảnh đính kèm: Ảnh test]({media_url})",
        content_kind="IMAGE",
        metadata={"media_urls": [media_url]},
        created_at=BASE_STAMP + timedelta(seconds=5),
    )
    db_session.commit()
    csrf_tok = issue_csrf_token(settings.admin_api_token)
    cookies = {CSRF_COOKIE_NAME: csrf_tok}
    state = {"inject_poll_error": False}

    def override(req, path, query):
        if path == media_url:
            return 200, PNG_1X1, "image/png"
        if state["inject_poll_error"] and path == f"/api/chat/{conv.id}/messages":
            return poll_status, json.dumps({"detail": f"Injected {poll_status}"}).encode("utf-8"), "application/json"
        return None

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=exe, headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(6000)
        page.add_init_script(MOCK_REPLY_SAFETY_INIT_SCRIPT)
        _mount_inbox_routes(page, api_client, admin_headers, cookies=cookies, override_handler=override)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}", wait_until="domcontentloaded")
        expect(page.locator(f'[data-pk-native-quote="{m_txt.id}"]')).to_be_visible(timeout=10000)

        # Seed sentinel storage for another conversation to distinguish 401 full purge vs 403/404.
        page.evaluate(
            """() => {
                sessionStorage.setItem('citilap_inbox_drafts_v1:other', 'other_draft');
                sessionStorage.setItem('citilap_inbox_note_drafts_v1:other', 'other_note');
            }"""
        )

        # Select a parent before starting the gated copy and opening the lightbox.
        page.locator(f'[data-pk-native-quote="{m_txt.id}"]').click()
        expect(page.locator("#pk-reply-preview-bar")).to_be_visible()
        draft_text = "Nháp đang gõ trước khi mất quyền"
        page.locator("#pk-live-reply-input").fill(draft_text)

        # Gate in-flight copy-text revalidation request before triggering background poll error.
        page.evaluate("() => { window.__gateSubstring = '/messages/around/'; }")
        page.locator(f'[data-pk-copy-msg-id="{m_txt.id}"]').click()
        page.wait_for_function("() => Boolean(window.__gatedResolvers['/messages/around/'])", timeout=5000)

        page.locator(f'.pk-bubble[data-msg-id="{m_img.id}"] .pk-msg-img-link').click()
        expect(page.locator("#pk-image-lightbox")).to_have_js_property("open", True)

        # Trigger authoritative background poll 401/403/404 on current thread.
        state["inject_poll_error"] = True
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")

        # Lightbox closed, reply preview cleared, copy read aborted.
        expect(page.locator("#pk-image-lightbox")).to_have_js_property("open", False, timeout=8000)
        expect(page.locator("#pk-reply-preview-bar")).to_be_hidden()
        expect(page.locator("#pk-reply-to-id")).to_have_value("")

        aborted = page.evaluate("() => window.__abortedUrls")
        assert any("/messages/around/" in u for u in aborted), aborted
        assert page.evaluate("() => window.__copiedTexts") == []

        other_draft, other_note = page.evaluate(
            """() => [
                sessionStorage.getItem('citilap_inbox_drafts_v1:other'),
                sessionStorage.getItem('citilap_inbox_note_drafts_v1:other'),
            ]"""
        )
        if poll_status == 401:
            expect(page.locator("#pk-live-reply-input")).to_have_value("")
            assert other_draft is None and other_note is None
        elif poll_status == 403:
            expect(page.locator("#pk-live-reply-input")).to_have_value("")
            assert other_draft == "other_draft" and other_note == "other_note"
        else:  # 404 preserves ordinary unsent text draft
            expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)
            assert other_draft == "other_draft" and other_note == "other_note"

        # Zero mark-read and zero implicit send.
        fetches = page.evaluate("() => window.__fetchLog")
        assert not any("/mark-read" in f["url"] for f in fetches), fetches
        assert not any("/human-reply" in f["url"] for f in fetches), fetches

        browser.close()


def test_p11_reply_web_browser_stale_non_current_poll_error_preserves_active_thread(
    api_client,
    admin_headers,
    db_session,
    monkeypatch,
):
    exe = _chromium_executable()
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")

    _, conv_a, _ = _seed_zalo_conv(db_session, "br_stale_a")
    _, conv_b, _ = _seed_zalo_conv(db_session, "br_stale_b", account_id=conv_a.account_id)
    media_b_url = "/api/media/files/med_rs_b"

    _add_zalo_msg(db_session, conv_a, msg_id="m_stale_a1", ext_id="9104001", text_body="Tin A")
    m_b_txt, _ = _add_zalo_msg(db_session, conv_b, msg_id="m_stale_b1", ext_id="9104002", text_body="Tin B gốc")
    m_b_img, _ = _add_zalo_msg(
        db_session,
        conv_b,
        msg_id="m_stale_b2",
        ext_id="9104003",
        text_body=f"[Ảnh đính kèm: Ảnh B]({media_b_url})",
        content_kind="IMAGE",
        metadata={"media_urls": [media_b_url]},
        created_at=BASE_STAMP + timedelta(seconds=5),
    )
    db_session.commit()
    csrf_tok = issue_csrf_token(settings.admin_api_token)
    cookies = {CSRF_COOKIE_NAME: csrf_tok}

    def override(req, path, query):
        if path == media_b_url:
            return 200, PNG_1X1, "image/png"
        return None

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=exe, headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(6000)
        page.add_init_script(MOCK_REPLY_SAFETY_INIT_SCRIPT)
        _mount_inbox_routes(page, api_client, admin_headers, cookies=cookies, override_handler=override)

        page.goto(f"{ORIGIN}/inbox?conv={conv_a.id}", wait_until="domcontentloaded")
        expect(page.locator('.pk-bubble[data-msg-id="m_stale_a1"]')).to_be_visible(timeout=10000)

        # Simulate a transport that completes even after cancellation.
        page.evaluate("() => { window.__deliverStalePoll = true; }")
        page.evaluate(f"() => {{ window.__gateSubstring = '/api/chat/{conv_a.id}/messages'; }}")
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function(
            f"() => Boolean(window.__gatedResolvers['/api/chat/{conv_a.id}/messages'])",
            timeout=5000,
        )

        # Switch to conv_b, set reply preview, open lightbox, type draft.
        page.locator('.pk-bubble[data-msg-id="m_stale_a1"]').click(button="right")
        expect(page.locator(".pk-context-tools")).to_be_visible()
        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator(".pk-context-tools")).to_have_count(0)
        expect(page.locator(f'[data-pk-native-quote="{m_b_txt.id}"]')).to_be_visible(timeout=10000)
        page.locator(f'[data-pk-native-quote="{m_b_txt.id}"]').click()
        page.locator("#pk-live-reply-input").fill("Nháp B an toàn")
        page.locator(f'.pk-bubble[data-msg-id="{m_b_img.id}"] .pk-msg-img-link').click()
        expect(page.locator("#pk-image-lightbox")).to_have_js_property("open", True)

        # Resolve stale conv_a poll with 403 -> MUST NOT clobber conv_b!
        page.evaluate(
            f"() => window.__gatedResolvers['/api/chat/{conv_a.id}/messages']({{ status: 403, body: {{ detail: 'Forbidden' }} }})"
        )
        page.wait_for_timeout(250)

        expect(page.locator("#pk-image-lightbox")).to_have_js_property("open", True)
        expect(page.locator("#pk-reply-preview-bar")).to_be_visible()
        expect(page.locator("#pk-reply-to-id")).to_have_value(m_b_txt.id)
        expect(page.locator("#pk-live-reply-input")).to_have_value("Nháp B an toàn")

        browser.close()
