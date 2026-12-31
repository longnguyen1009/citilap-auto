"""Z03 synthetic source, destination and confirmation tests."""
import json
from unittest.mock import patch

import pytest
from sqlalchemy import select
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client
from test_p11_reply_safety import _add_zalo_msg, _csrf_cookie_and_token, _seed_zalo_conv

from app.config import settings
from app.core.desk_collab import ConversationAssignment, create_desk_user, update_desk_user_policy
from app.core.engine import set_stop_all
from app.core.models import Task


@pytest.fixture
def pair(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    _, a, _ = _seed_zalo_conv(db_session, "src")
    _, b, conn = _seed_zalo_conv(db_session, "dst")
    m, meta = _add_zalo_msg(db_session, a, msg_id="original", ext_id="92341", text_body="Hẹn 0901234567")
    db_session.commit()
    return a, b, m, meta, conn


@pytest.mark.parametrize("desk", [False, True])
def test_explicit_confirmation_and_replay(pair, db_session, api_client, admin_headers, desk):
    a, b, m, _, _ = pair
    thread = api_client.get(f"/api/desk/v1/threads/{a.id}/messages", headers=admin_headers).json()
    assert thread["messages"][0]["can_forward_text"] is True
    csrf = _csrf_cookie_and_token(api_client)

    def post(ticket=""):
        body = {"target_id": b.id, "confirmation": ticket}
        if desk:
            return api_client.post(f"/api/desk/v1/threads/{a.id}/messages/{m.id}/forward",
                                   headers=admin_headers, json=body)
        return api_client.post(f"/api/chat/{a.id}/messages/{m.id}/forward",
                               headers=admin_headers, data={**body, "csrf_token": csrf})

    result = post()
    assert result.status_code == 200, result.text
    assert "no-store" in result.headers["cache-control"]
    data = result.json()
    assert data["preview"]["text"] == m.content_text
    assert data["preview"]["recipient"] == b.customer_name
    assert db_session.scalar(select(Task)) is None
    ticket = data["confirmation"]
    with patch("app.api.routes_desk.time.time", return_value=int(ticket.split(".")[0]) + 121):
        assert post(ticket).status_code == 409
    assert post(ticket[:-1] + ("a" if ticket[-1] != "a" else "b")).status_code == 409
    assert db_session.scalar(select(Task)) is None
    sent = post(ticket)
    assert sent.status_code == 200, sent.text
    replay = post(ticket).json()
    assert replay["action"] == "IDEMPOTENT_REPLAY"
    assert replay["created_task_id"] == sent.json()["created_task_id"]
    task = db_session.scalars(select(Task)).one()
    assert task.account_id == b.account_id and task.conversation_id == b.id
    assert json.loads(task.payload_json)["text"] == m.content_text


def test_recheck_changed_text_target_recall_acl_and_stop(pair, db_session, api_client, admin_headers):
    a, b, m, meta, conn = pair
    csrf = _csrf_cookie_and_token(api_client)
    url = f"/api/chat/{a.id}/messages/{m.id}/forward"

    def post(ticket="", target=b.id, token=csrf):
        return api_client.post(url, headers=admin_headers, data={
            "target_id": target, "confirmation": ticket, "csrf_token": token,
        })

    assert post(token="bad").status_code == 403
    assert post(target=a.id).status_code == 422
    ticket = post().json()["confirmation"]
    _, c, _ = _seed_zalo_conv(db_session, "other")
    db_session.commit()
    assert post(ticket, c.id).status_code == 409
    for obj, field, new, code in [
        (m, "content_text", "Sửa", 409), (m, "content_text", "https://cdn.test/?sig=synthetic", 422),
        (m, "content_text", "/api/media/files/test", 422), (meta, "content_kind", "IMAGE", 422),
        (meta, "metadata_json", '{"vanished": true}', 422), (meta, "metadata_json", '{"deleted": true}', 422),
        (b, "context_version", 32, 409), (b, "customer_name", "Khác", 409),
        (b, "handoff_version", 19, 409), (conn, "external_id", "rebound", 409),
        (conn, "enabled", False, 403),
    ]:
        old = getattr(obj, field)
        setattr(obj, field, new)
        db_session.commit()
        result = post(ticket)
        assert result.status_code == code, (field, result.text)
        setattr(obj, field, old)
        db_session.commit()
    set_stop_all(db_session, True)
    db_session.commit()
    assert post(ticket).status_code == 423
    assert db_session.scalar(select(Task)) is None


def test_desk_copy_refreshes_view_only_projection_and_rechecks_access(pair, db_session, api_client):
    a, b, m, meta, _ = pair
    sale, _, token = create_desk_user(
        db_session, username="reader", display_name="Sale", role="SALE",
        explicit_account_scope=True, allowed_account_ids=[a.account_id, b.account_id],
        permissions={"view": True, "send": False, "view_phone": False},
    )
    db_session.commit()

    def copy(conv):
        return api_client.get(f"/api/desk/v1/threads/{conv.id}/messages/{m.id}/copy",
                              headers={"Authorization": f"Bearer {token}"})

    assert copy(b).status_code == 404
    m.content_text = "Edited 0901234567"
    db_session.commit()
    response = copy(a)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert "0901234567" not in response.text and "Edited" in response.json()["text"]
    meta.metadata_json = '{"vanished":true}'
    db_session.commit()
    assert copy(a).status_code == 409
    update_desk_user_policy(db_session, sale.id, allowed_account_ids=[b.account_id], permissions={"view": True})
    db_session.commit()
    assert copy(a).status_code == 403
    assert db_session.scalar(select(Task)) is None


def test_sale_mask_actor_binding_and_revocation(pair, db_session, api_client, admin_headers):
    a, b, m, _, _ = pair
    accounts = [a.account_id, b.account_id]
    permissions = {"view": True, "send": True, "view_phone": False}
    sale, _, token = create_desk_user(db_session, username="forwarder", display_name="Sale", role="SALE",
                                     explicit_account_scope=True, allowed_account_ids=accounts, permissions=permissions)
    db_session.commit()

    def post(ticket="", headers=None):
        return api_client.post(f"/api/desk/v1/threads/{a.id}/messages/{m.id}/forward",
                               headers=headers or {"Authorization": f"Bearer {token}"},
                               json={"target_id": b.id, "confirmation": ticket})

    result = post()
    assert result.status_code == 200, result.text
    assert "0901234567" not in result.text
    ticket = result.json()["confirmation"]
    assert post(ticket, admin_headers).status_code == 409
    for ids, perms in [([b.account_id], permissions), ([a.account_id], permissions),
                       (accounts, {**permissions, "send": False}), (accounts, {**permissions, "view": False})]:
        update_desk_user_policy(db_session, sale.id, allowed_account_ids=ids, permissions=perms)
        db_session.commit()
        assert post(ticket).status_code == 403
    assert db_session.scalar(select(Task)) is None


def test_assignment_masked_send_and_uncertain_fence(pair, db_session, api_client, admin_headers):
    a, b, m, _, _ = pair
    accounts = [a.account_id, b.account_id]
    sale, _, token = create_desk_user(
        db_session, username="assigned", display_name="Sale", role="SALE",
        explicit_account_scope=True, allowed_account_ids=accounts,
        permissions={"view": True, "send": True, "view_phone": False},
    )
    other, _, _ = create_desk_user(db_session, username="other", display_name="Sale B", role="SALE")
    assignment = ConversationAssignment(conversation_id=b.id, assigned_user_id=other.id)
    db_session.add(assignment)
    db_session.commit()

    def post(ticket=""):
        return api_client.post(
            f"/api/desk/v1/threads/{a.id}/messages/{m.id}/forward",
            headers={"Authorization": f"Bearer {token}"}, json={"target_id": b.id, "confirmation": ticket},
        )

    assert post().status_code == 409
    assignment.assigned_user_id = sale.id
    db_session.commit()
    preview = post().json()
    assert "0901234567" not in preview["preview"]["text"]
    sent = post(preview["confirmation"])
    assert sent.status_code == 200, sent.text
    task = db_session.scalars(select(Task)).one()
    assert json.loads(task.payload_json)["text"] == preview["preview"]["text"]
    assert "0901234567" not in task.payload_json
    task.status = "UNCERTAIN"
    db_session.commit()
    assert post(preview["confirmation"]).json()["delivery_status"] == "uncertain"
    assert post().status_code == 409
    assert db_session.scalars(select(Task)).one().id == task.id


def test_z03_web_browser_explicit_target_preview_cancel_and_confirm(pair, db_session, api_client, admin_headers):
    from playwright.sync_api import expect, sync_playwright
    from test_p11_reply_safety import (
        CSRF_COOKIE_NAME, MOCK_REPLY_SAFETY_INIT_SCRIPT, ORIGIN, _chromium_executable, _mount_inbox_routes,
    )

    a, b, m, _, _ = pair
    b.account_id = a.account_id
    pair[4].account_id = a.account_id
    _add_zalo_msg(db_session, b, msg_id="existing", ext_id="9999", text_body="Tin khác")
    db_session.commit()
    csrf = _csrf_cookie_and_token(api_client)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium_executable(), headless=True)
        page = browser.new_page()
        page.set_default_timeout(6000)
        page.add_init_script(MOCK_REPLY_SAFETY_INIT_SCRIPT)
        _mount_inbox_routes(page, api_client, admin_headers, cookies={CSRF_COOKIE_NAME: csrf})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{ORIGIN}/inbox?conv={a.id}")
        button = page.locator('[data-pk-forward="original"]')
        draft = page.locator("#pk-live-reply-input")
        expect(button).to_be_visible()
        draft.fill("Bản nháp chưa gửi")
        confirm = page.locator("#pk-forward-confirm")
        dialog = page.locator("#pk-forward")
        # A late preview for the first target must not replace a different recipient.
        button.click()
        picker = page.locator("#pk-forward-target")
        page.evaluate("""() => {
            window.__deliverStalePoll = true;
            window.__gateSubstring = '/forward';
        }""")
        picker.select_option(b.id)
        page.wait_for_function("() => !!window.__gatedResolvers['/forward']")
        picker.select_option("")
        page.evaluate("""() => window.__gatedResolvers['/forward']({
          status: 200, body: {preview: {text: 'Stale', target_id: 'bad'}, confirmation: 'stale'}
        })""")
        expect(confirm).to_be_disabled()
        expect(page.locator("#pk-forward-body")).to_be_hidden()
        page.locator("#pk-forward-cancel").click()
        for cancel in (True, False):
            button.click()
            expect(dialog).to_be_visible()
            expect(confirm).to_be_disabled()
            page.locator("#pk-forward-target").select_option(b.id)
            expect(confirm).to_be_enabled()
            expect(page.locator("#pk-forward-body")).to_have_text(m.content_text)
            expect(page.locator("#pk-forward-who")).to_contain_text(b.customer_name)
            assert db_session.scalar(select(Task)) is None
            if cancel:
                page.keyboard.press("Escape")
                expect(dialog).to_be_hidden()
        with page.expect_response(lambda res: res.url.endswith("/forward")) as result:
            page.evaluate("() => { const btn = document.querySelector('#pk-forward-confirm'); btn.click(); btn.click(); }")
        assert result.value.status == 200
        expect(dialog).to_be_hidden()
        expect(page.locator("#app-toast-text")).to_contain_text("xếp hàng")
        expect(draft).to_have_value("Bản nháp chưa gửi")
        assert db_session.scalars(select(Task)).one().conversation_id == b.id
        requests = page.evaluate("() => window.__fetchLog.map(f => f.url)")
        assert len([u for u in requests if u.endswith("/forward")]) == 4
        assert not any("/mark-read" in u or "/human-reply" in u for u in requests)
        assert not errors
        browser.close()
