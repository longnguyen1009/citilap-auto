"""Tests for RevidAPI Social Chrome Extension integration & ported Facebook utilities."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.core.engine import set_stop_all
from app.core.models import Account, Conversation, GroupMode, Task, TaskStatus
from app.db import get_db
from app.transport.playwright_facebook import (
    clean_facebook_url,
    extract_posts_from_graphql_payload,
    extract_vn_phones,
    fold_vietnamese_name,
    verify_messenger_recipient,
)


def _admin_headers() -> dict[str, str]:
    return {"X-Admin-Token": "test-admin-secret-token"}


def test_extension_files_copied_and_valid_manifest() -> None:
    ext_dir = Path(__file__).resolve().parents[2] / "extension"
    manifest_path = ext_dir / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    for required_file in (
        "popup.html",
        "popup.css",
        "popup.js",
        "options.html",
        "options.js",
        "background.js",
        "content.js",
        "fb-parse.js",
        "net-hook.js",
        "scan.js",
        "scanner.js",
        "icons/icon16.png",
        "icons/icon32.png",
        "icons/icon48.png",
        "icons/icon128.png",
    ):
        assert (ext_dir / required_file).is_file(), f"Missing {required_file}"


def test_extract_vn_phones_strict_and_loose() -> None:
    text = "Cần mua laptop Dell tầm 10tr, liên hệ mình số 0987 654 321 hoặc +84912345678, zalo 0905.111.222 nhé!"
    phones = extract_vn_phones(text)
    assert phones == ["0912345678", "0987654321", "0905111222"]


def test_clean_facebook_url_and_comet_graphql_extraction() -> None:
    dirty = "https://www.facebook.com/groups/1001/posts/9876543210123/?__cft__[0]=AZV123&__tn__=%2CO%2CP-R#section"
    assert clean_facebook_url(dirty) == "https://www.facebook.com/groups/1001/posts/9876543210123/"

    comet_payload = json.dumps(
        {
            "data": {
                "node": {
                    "comet_sections": {
                        "content": {
                            "story": {
                                "post_id": "998877665544",
                                "message": {
                                    "text": "Cần tìm mua laptop sinh viên tầm 10tr có phím số, sđt 0978.123.456"
                                },
                                "actors": [
                                    {
                                        "id": "100099887766",
                                        "name": "Nguyễn Minh Tuấn",
                                        "url": "https://www.facebook.com/profile.php?id=100099887766&__cft__[0]=abc",
                                    }
                                ],
                                "permalink_url": "https://www.facebook.com/groups/1001/posts/998877665544/?__tn__=H-R",
                                "creation_time": 1700000000,
                            }
                        }
                    }
                }
            }
        }
    )
    posts = extract_posts_from_graphql_payload(comet_payload)
    assert len(posts) == 1
    p = posts[0]
    assert p.fb_post_id == "998877665544"
    assert p.author_id == "100099887766"
    assert p.author_name == "Nguyễn Minh Tuấn"
    assert p.extracted_phones == ["0978123456"]
    assert p.post_url == "https://www.facebook.com/groups/1001/posts/998877665544/"
    assert p.author_url == "https://www.facebook.com/profile.php?id=100099887766"


def test_verify_messenger_recipient_guards_against_wrong_thread(db_session: Session) -> None:
    assert fold_vietnamese_name("Nguyễn Văn Đạt") == "nguyen van dat"

    ok, reason = verify_messenger_recipient(
        "https://www.facebook.com/messages/t/1000555666",
        expected_thread_id="1000555666",
        expected_customer_name="Nguyễn Văn Đạt",
        observed_title="Nguyen Van Dat",
    )
    assert ok is True
    assert reason == "RECIPIENT_VERIFIED"

    ok_bad_url, reason_bad_url = verify_messenger_recipient(
        "https://www.facebook.com/messages/requests",
        expected_thread_id="1000555666",
    )
    assert ok_bad_url is False
    assert "MESSENGER_URL_THREAD_MISMATCH" in reason_bad_url

    ok_bad_title, reason_bad_title = verify_messenger_recipient(
        "https://www.facebook.com/messages/t/1000555666",
        expected_thread_id="1000555666",
        expected_customer_name="Nguyễn Văn Đạt",
        observed_title="Lê Thị Hồng",
    )
    assert ok_bad_title is False
    assert "MESSENGER_TITLE_NAME_MISMATCH" in reason_bad_title


def test_extension_bridge_endpoints_and_ui(db_session: Session, monkeypatch: object) -> None:
    from pytest import MonkeyPatch

    mp = monkeypatch if isinstance(monkeypatch, MonkeyPatch) else None
    if mp is not None:
        mp.setattr(settings, "admin_api_token", "test-admin-secret-token")

    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app)
        # 1. GET /api/health
        r_health = client.get("/api/health", headers=_admin_headers())
        assert r_health.status_code == 200
        data_health = r_health.json()
        assert data_health["ok"] is True
        assert any(a["id"] == "acc_sale_1" for a in data_health["accounts"])

        # 2. POST /api/extension/sync
        r_sync = client.post(
            "/api/extension/sync",
            headers=_admin_headers(),
            json={
                "platform": "facebook",
                "accountId": "acc_sale_1",
                "label": "Sale 1 (Sinh viên — Đã đồng bộ Extension)",
                "cookies": {"c_user": "1000123456", "present_keys": ["c_user", "xs"]},
                "cookieCount": 2,
                "missing": [],
            },
        )
        assert r_sync.status_code == 200
        assert r_sync.json()["loggedIn"] is True

        # 3. POST /api/extension/groups
        r_grp = client.post(
            "/api/extension/groups",
            headers=_admin_headers(),
            json={
                "accountId": "acc_sale_1",
                "groups": [
                    {"groupId": "177509761233313", "name": "Hội Laptop Sinh Viên Bách Khoa"},
                ],
            },
        )
        assert r_grp.status_code == 200
        assert r_grp.json()["added"] == 1

        # 4. POST /api/extension/leads (processes lead through FacebookGroupPipeline + Guardrail + Phone extraction)
        r_leads = client.post(
            "/api/extension/leads",
            headers=_admin_headers(),
            json={
                "platform": "facebook",
                "accountId": "acc_sale_1",
                "groupId": "grp_sv",
                "source": "extension-feed",
                "leads": [
                    {
                        "author": "Lê Minh Khoa",
                        "authorUrl": "https://www.facebook.com/profile.php?id=1000888999111",
                        "text": "Cần tìm mua laptop tầm 10tr học kế toán có phím số pin ổn, sđt 0988 777 666",
                        "postUrl": "https://www.facebook.com/groups/1001/posts/555666777888/",
                    }
                ],
            },
        )
        assert r_leads.status_code == 200
        leads_data = r_leads.json()
        assert leads_data["ok"] is True
        assert leads_data["created"] == 1
        assert leads_data["withPhone"] == 1
        item = leads_data["items"][0]
        assert item["phones"] == ["0988777666"]
        assert item["rendered_comment_text"] is not None
        assert "Dell Latitude 3520" in item["rendered_comment_text"]

        # 5. Ensure AI_AUTO and STOP_ALL=False to test /api/bridge/next -> /api/bridge/result flow
        acc = db_session.get(Account, "acc_sale_1")
        assert acc is not None
        acc.group_mode = GroupMode.AI_AUTO.value
        db_session.commit()
        set_stop_all(db_session, enabled=False, actor="test")

        first_task_id = item["created_task_id"]
        if first_task_id is None:
            r_leads_auto = client.post(
                "/api/extension/leads",
                headers=_admin_headers(),
                json={
                    "platform": "facebook",
                    "accountId": "acc_sale_1",
                    "groupId": "grp_sv",
                    "source": "extension-feed",
                    "leads": [
                        {
                            "author": "Trần Quốc Tuấn",
                            "authorUrl": "https://www.facebook.com/profile.php?id=1000777666555",
                            "text": "Cần mua laptop tầm 10tr học kế toán có phím số, liên hệ 0912.333.444",
                            "postUrl": "https://www.facebook.com/groups/1001/posts/555666777999/",
                        }
                    ],
                },
            )
            assert r_leads_auto.status_code == 200
            first_task_id = r_leads_auto.json()["items"][0]["created_task_id"]
        assert first_task_id is not None

        url = "/api/bridge/next?account_id=acc_sale_1"
        headers = {**_admin_headers(), "Origin": "chrome-extension://" + "a" * 32}
        assert client.get(url, headers=headers).status_code == 405
        assert client.post(url, headers={**_admin_headers(), "Origin": "https://other.test"}).status_code == 403
        assert client.post(url + "&platform=zalo", headers=headers).status_code == 422
        db_session.add(Conversation(id="api_thread", channel_type="PERSONAL", account_id=acc.id,
                                    external_thread_id="meta_msg:42"))
        db_session.flush()
        for task_type in ("MESSENGER_SEND", "PAGE_POST", "GROUP_SCAN"):
            db_session.add(Task(
                id=task_type, type=task_type, priority=0, idempotency_key=task_type, account_id=acc.id,
                conversation_id="api_thread", payload_json='{"external_thread_id":"meta_msg:42","text":"fixture"}',
            ))
        db_session.commit()
        assert client.post(url + "&kind=dm", headers=headers).json()["task"] is None
        r_next = client.post(url, headers=headers)
        assert r_next.status_code == 200
        next_task = r_next.json()["task"]
        assert next_task is not None
        assert next_task["id"] == first_task_id
        for task_type in ("MESSENGER_SEND", "PAGE_POST", "GROUP_SCAN"):
            assert db_session.get(Task, task_type).status == TaskStatus.PENDING.value
        assert client.post(url, headers=headers).json()["reason"] == "ACCOUNT_LOCK_BUSY"
        assert client.post("/api/bridge/result", headers=headers, json={"taskId": first_task_id}).status_code == 422
        stale = client.post("/api/bridge/result", headers=headers, json={
            "taskId": first_task_id, "workerId": next_task["workerId"],
            "taskLeaseGeneration": next_task["taskLeaseGeneration"],
            "accountLockGeneration": next_task["accountLockGeneration"] + 1,
            "result": {"ok": True, "sent": True},
        })
        assert stale.status_code == 409
        assert client.post(url, headers=headers).json()["reason"] == "ACCOUNT_LOCK_BUSY"

        r_res = client.post(
            "/api/bridge/result",
            headers=_admin_headers(),
            json={
                "taskId": first_task_id,
                "workerId": next_task["workerId"],
                "taskLeaseGeneration": next_task["taskLeaseGeneration"],
                "accountLockGeneration": next_task["accountLockGeneration"],
                "result": {"ok": True, "sent": True},
            },
        )
        # A successful click without a Facebook comment ID is unresolved.
        assert r_res.status_code == 200
        assert r_res.json()["status"] == TaskStatus.UNCERTAIN.value
        assert client.post(url, headers=headers).json() == {"ok": True, "task": None}
        db_session.expire_all()
        t_db = db_session.get(Task, first_task_id)
        assert t_db is not None and t_db.status == TaskStatus.UNCERTAIN.value

        # 6. GET /extension Dark UI page
        r_ui = client.get("/extension", headers=_admin_headers())
        assert r_ui.status_code == 200
        assert "RevidAPI × CitiLap Social" in r_ui.text
    finally:
        app.dependency_overrides.clear()


def test_shadow_approval_inbox_handoff_messenger_observe_f4_publish_and_pancake_kb(
    db_session: Session,
    monkeypatch: object,
) -> None:
    from pytest import MonkeyPatch

    from app.core.models import (
        Conversation,
        DiscoveredPost,
        DiscoveredPostStatus,
        FacebookGroup,
        HandoffState,
        PublishPlan,
        PublishPlanStatus,
    )

    mp = monkeypatch if isinstance(monkeypatch, MonkeyPatch) else None
    if mp is not None:
        mp.setattr(settings, "admin_api_token", "test-admin-secret-token")

    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app)
        # Obtain CSRF cookie from GET /
        r_dash = client.get("/", headers=_admin_headers())
        assert r_dash.status_code == 200
        csrf_token = r_dash.cookies.get("bridge_csrf")
        assert csrf_token

        json_headers = {
            **_admin_headers(),
            "X-CSRF-Token": csrf_token,
            "Accept": "application/json",
        }

        # 1. Ensure acc_sale_1 is in SHADOW mode so scanning creates a SHADOW_LOGGED post without a task
        acc = db_session.get(Account, "acc_sale_1")
        assert acc is not None
        acc.group_mode = GroupMode.SHADOW.value
        db_session.commit()
        set_stop_all(db_session, enabled=False, actor="test")

        r_leads = client.post(
            "/api/extension/leads",
            headers=json_headers,
            json={
                "platform": "facebook",
                "accountId": "acc_sale_1",
                "groupId": "grp_sv",
                "source": "extension-feed",
                "leads": [
                    {
                        "author": "Phạm Hoàng Long",
                        "authorUrl": "https://www.facebook.com/profile.php?id=1000666555444",
                        "text": "Cần tìm mua laptop tầm 10tr học kế toán có phím số pin ổn, sđt 0934 555 666",
                        "postUrl": "https://www.facebook.com/groups/1001/posts/777888999111/",
                    }
                ],
            },
        )
        assert r_leads.status_code == 200
        shadow_item = r_leads.json()["items"][0]
        assert shadow_item["status"] == DiscoveredPostStatus.SHADOW_LOGGED.value
        assert shadow_item["created_task_id"] is None
        dp_id = shadow_item["discovered_post_id"]

        # 2. Approve the SHADOW_LOGGED comment via /api/discovered-posts/{dp_id}/approve-comment
        r_approve = client.post(
            f"/api/discovered-posts/{dp_id}/approve-comment",
            headers=json_headers,
            data={"csrf_token": csrf_token, "redirect_to": "/extension"},
        )
        assert r_approve.status_code == 200
        app_data = r_approve.json()
        assert app_data["ok"] is True
        approved_task_id = app_data["task_id"]
        assert approved_task_id is not None

        # Switch acc_sale_1 to AI_AUTO so authorize_dispatch allows sending the approved comment
        acc.group_mode = GroupMode.AI_AUTO.value
        db_session.commit()

        r_next = client.post("/api/bridge/next?account_id=acc_sale_1", headers=_admin_headers())
        assert r_next.status_code == 200
        task_payload = r_next.json()["task"]
        assert task_payload is not None
        assert task_payload["id"] == approved_task_id
        assert task_payload["options"]["url"] == "https://www.facebook.com/groups/1001/posts/777888999111/"

        r_done = client.post(
            "/api/bridge/result",
            headers=json_headers,
            json={
                "taskId": approved_task_id,
                "workerId": task_payload["workerId"],
                "taskLeaseGeneration": task_payload["taskLeaseGeneration"],
                "accountLockGeneration": task_payload["accountLockGeneration"],
                "result": {"ok": True, "sent": True, "external_id": "827362901"},
            },
        )
        assert r_done.status_code == 200
        db_session.expire_all()
        dp_after = db_session.get(DiscoveredPost, dp_id)
        assert dp_after is not None
        assert dp_after.status == DiscoveredPostStatus.COMMENTED.value
        assert dp_after.external_comment_id == "827362901"

        # 3. Detect customer reply on our comment via /api/extension/comment-replies
        r_reply = client.post(
            "/api/extension/comment-replies",
            headers=json_headers,
            json={
                "accountId": "acc_sale_1",
                "postUrl": "https://www.facebook.com/groups/1001/posts/777888999111/?__cft__[0]=xyz",
                "comments": [
                    {
                        "author": "Phạm Hoàng Long",
                        "parentCommentId": "827362901",
                        "authorUrl": "https://www.facebook.com/profile.php?id=1000666555444",
                        "text": "Shop inbox gửi ảnh thật chiếc Dell Latitude 3520 giúp mình nhé!",
                    }
                ],
            },
        )
        assert r_reply.status_code == 200
        assert r_reply.json()["matched_replies"] == 1
        assert r_reply.json()["has_customer_reply"] is True

        # 4. Open Unified Inbox Conversation from the Group post (/api/discovered-posts/{dp_id}/open-conversation)
        r_open_conv = client.post(
            f"/api/discovered-posts/{dp_id}/open-conversation",
            headers=json_headers,
            data={"csrf_token": csrf_token},
        )
        assert r_open_conv.status_code == 200
        conv_id = r_open_conv.json()["conversation_id"]
        assert r_open_conv.json()["source_tag"] == "src:group:grp_sv"

        # 5. Observe Personal Messenger messages via /api/extension/messenger-observe
        conv_row = db_session.get(Conversation, conv_id)
        assert conv_row is not None
        conv_row.chatwoot_conversation_id = 4101
        conv_row.handoff_state = HandoffState.AI_DRAFT.value
        db_session.commit()

        r_msg_obs = client.post(
            "/api/extension/messenger-observe",
            headers=json_headers,
            json={
                "accountId": "acc_sale_1",
                "threadId": "1000666555444",
                "customerName": "Phạm Hoàng Long",
                "sourceGroupId": "grp_sv",
                "chatwootConversationId": 4101,
                "messages": [
                    {
                        "externalMsgId": "ext_m_1000666555444_1",
                        "text": "Mình có tầm 10tr cần mua máy Dell học kế toán có phím số",
                        "isOutgoing": False,
                    }
                ],
            },
        )
        assert r_msg_obs.status_code == 200
        obs_json = r_msg_obs.json()
        assert obs_json["ok"] is True
        assert obs_json["ingested"] == 1
        assert obs_json["conversation_id"] == conv_id

        # 6. Test F4 Group Negative Feedback & Reset
        r_fb1 = client.post(
            "/api/groups/grp_sv/negative-feedback",
            headers=json_headers,
            data={"csrf_token": csrf_token, "reason": "Comment deleted #1"},
        )
        assert r_fb1.status_code == 200
        assert r_fb1.json()["negative_feedback_count"] == 1
        assert r_fb1.json()["allow_comment"] is True

        r_fb2 = client.post(
            "/api/groups/grp_sv/negative-feedback",
            headers=json_headers,
            data={"csrf_token": csrf_token, "reason": "Comment deleted #2"},
        )
        assert r_fb2.status_code == 200
        assert r_fb2.json()["negative_feedback_count"] == 2
        assert r_fb2.json()["allow_comment"] is False

        r_reset = client.post(
            "/api/groups/grp_sv/reset-feedback",
            headers={"X-Admin-Token": "test-admin-secret-token"},
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert r_reset.status_code == 303
        db_session.expire_all()
        grp_sv = db_session.get(FacebookGroup, "grp_sv")
        assert grp_sv is not None and grp_sv.allow_comment is True and grp_sv.negative_feedback_count == 0

        # 7. Test PublishPlan creation & REJECTED -> F4 trigger
        r_pub = client.post(
            "/api/publish-plans/create",
            headers=json_headers,
            data={
                "csrf_token": csrf_token,
                "account_id": "acc_sale_1",
                "target_type": "GROUP",
                "target_id": "grp_sv",
                "skus_csv": "CL-DL-3520-01,CL-TP-T14G2-01",
            },
        )
        assert r_pub.status_code == 200
        plan_id = r_pub.json()["plan_id"]
        assert "Dell Latitude 3520" in r_pub.json()["rendered_text"]

        r_state = client.post(
            f"/api/publish-plans/{plan_id}/state",
            headers=json_headers,
            data={"csrf_token": csrf_token, "dom_state": "APPROVED", "external_post_id": "fb_grp_post_888"},
        )
        assert r_state.status_code == 200
        assert r_state.json()["status"] == PublishPlanStatus.APPROVED.value
        db_session.expire_all()
        pp_row = db_session.get(PublishPlan, plan_id)
        assert pp_row is not None and pp_row.external_post_id == "fb_grp_post_888"

        # 8. Test Pancake Chat KB PII Redaction & 70/30 Split endpoint (/api/kb/pancake-process)
        r_kb = client.post(
            "/api/kb/pancake-process",
            headers=json_headers,
            json={
                "conversations": [
                    {
                        "conversation_id": f"pancake_conv_{idx}",
                        "messages": [
                            {"sender": "customer", "text": "SĐT mình 0912345678 ở Quận 1, tìm máy tầm 12tr"},
                            {"sender": "sale", "text": "Dạ mẫu này giá 11.8 triệu bảo hành 6 tháng ạ"},
                        ],
                    }
                    for idx in range(10)
                ],
                "train_ratio": 0.7,
            },
        )
        assert r_kb.status_code == 200
        kb_data = r_kb.json()
        assert kb_data["ok"] is True
        assert kb_data["total_conversations"] == 10
        assert kb_data["kb_train_count"] + kb_data["eval_set_count"] == 10
        all_docs = kb_data["kb_train_docs"] + kb_data["eval_set_docs"]
        sample_turn_text = all_docs[0]["turns"][0]["text"]
        assert "[PHONE]" in sample_turn_text
        assert "0912345678" not in sample_turn_text
        assert "[CATALOG_PRICE]" in all_docs[0]["turns"][1]["text"]
    finally:
        app.dependency_overrides.clear()
