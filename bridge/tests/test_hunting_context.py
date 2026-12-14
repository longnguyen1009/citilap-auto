"""Săn khách V2.6–V2.9. Synthetic data only, no external services."""

import json
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task
from app.core.models import HuntContext, TaskStatus
from app.hunting import album, vision
from app.hunting.context import Reading, prompt
from app.transport import FacebookGroupPipeline
from app.transport.playwright_facebook import GroupPlaywrightDriver, _FB_GROUP_DOM_EXTRACT_JS

PID = "91000001"
SALE = "acc_sale_1"
GROUP = "grp_sv"
BODY = "Cần tìm laptop tầm 10tr học kế toán"


class Page:
    url = "https://www.facebook.com/groups/123/"
    mouse = SimpleNamespace(wheel=lambda x, y: None)

    def __init__(self, text=BODY, comments=None, photos=None):
        self.card = dict(
            text=text,
            author_href="/user/12345678",
            author_name="An",
            permalink_href=f"/groups/123/posts/{PID}",
            comments=comments or [],
            photos=photos or [],
            photo_total=len(photos or []),
        )

    def evaluate(self, js):
        return [self.card] if js == _FB_GROUP_DOM_EXTRACT_JS else []


def scan(db, catalog, page):
    return GroupPlaywrightDriver().scan_and_process_group_page(
        db,
        account_id=SALE,
        group_id=GROUP,
        page=page,
        pipeline=FacebookGroupPipeline(catalog_adapter=catalog),
        scroll_steps=1,
        allowed=lambda: True,
    )


def note(db):
    return json.loads(db.get(HuntContext, (GROUP, PID)).notes_json)


def test_image_only_album_resumes_without_repeating(db_session, catalog_fixture, monkeypatch):
    page = Page("", photos=["10101010", "20202020", "30303030"])
    calls = []
    monkeypatch.setattr(vision.options, "hunting_photo_limit", 2)

    def capture(page, pid, card, allowed, deadline, remaining, cached):
        batch = [(i, b"pixels") for i in range(3) if i not in cached][:remaining]
        calls.extend(i for i, _ in batch)
        return batch

    monkeypatch.setattr(album, "capture", capture)
    monkeypatch.setattr(vision, "local_ocr", lambda images, t: ["RTX 4060 16GB RAM 18.500.000"] * len(images))
    monkeypatch.setattr(vision, "vision", lambda *_: {})
    first = scan(db_session, catalog_fixture, page)
    assert first["understood"] == 2 and first["photos"] == 3 and not first["created_task_ids"]
    assert first["discovered_posts"][0].intent == "IMAGE_REVIEW"
    second = scan(db_session, catalog_fixture, page)
    assert second["understood"] == 3 and calls == [0, 1, 2]
    assert not second["created_task_ids"]
    assert "18.500.000" not in prompt("", note(db_session))
    assert "RTX 4060" in prompt("", note(db_session))
    assert "pixels" not in db_session.get(HuntContext, (GROUP, PID)).notes_json


def test_owner_reply_separated_from_others(db_session, catalog_fixture):
    page = Page(
        comments=[
            dict(id="1", author_id="888888", text="Đã mua rồi, 0998887766"),
            dict(id="2", parent="1", author_id="12345678", text="Mình tăng lên 15tr nhé"),
            dict(id="3", parent="2", author_id="", text="Bán 30tr"),
        ]
    )
    result = scan(db_session, catalog_fixture, page)
    n = note(db_session)
    assert not n["closed"] and n["review"] and result["comments"] == 3
    assert n["comments"][1]["parent"] == "1" and n["comments"][2]["parent"] == "2"
    assert "0998887766" not in str(n)
    summary = prompt(BODY, n)
    assert "15tr" in summary and "30tr" not in summary
    assert not result["created_task_ids"] and result["discovered_posts"][0].content_text == BODY


def test_update_blocks_already_queued_ai_comment(db_session, catalog_fixture):
    db = db_session
    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db,
        account_id=SALE,
        group_id=GROUP,
        fb_post_id=PID,
        author_id="12345678",
        author_name="An",
        content_text=BODY,
    )
    assert task
    result = scan(
        db, catalog_fixture, Page(comments=[dict(id="9", author_id="12345678", text="Em đã mua được rồi")])
    )
    assert result["already_seen_count"] == 1 and note(db)["closed"]
    from app.hunting.cases import ranked

    assert not ranked(db, SALE)
    lock = acquire_account_lock(db, account_id=SALE, worker_id="review")
    lease = lease_next_task(db, account_id=SALE, worker_id="review")
    ok, reason = authorize_dispatch(
        db,
        task_id=task.id,
        worker_id="review",
        task_lease_generation=lease.lease_generation,
        account_lock_generation=lock.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert not ok and reason == "HUNT_CONTEXT_REQUIRES_REVIEW"
    assert task.status == TaskStatus.CANCELLED_STALE.value


def test_no_fake_reading_when_ocr_unavailable(db_session, catalog_fixture):
    result = scan(db_session, catalog_fixture, Page(photos=["11223344"]))
    assert result["understood"] == 0 and result["review"] == 1 and not result["created_task_ids"]
    assert note(db_session)["photos"] == []


def test_no_capture_after_stop_and_no_wrong_group(db_session, monkeypatch):
    monkeypatch.setattr(vision, "local_ocr", lambda *_: (_ for _ in ()).throw(AssertionError()))
    assert vision.analyse([b"a"], lambda: False, time.monotonic() + 1) == []
    read = Reading(db_session, GROUP, lambda: False, time.monotonic() + 1)
    assert not read.resolve([SimpleNamespace(fb_post_id=PID)])
    assert db_session.get(HuntContext, (GROUP, PID)) is None


def test_vision_requires_opt_in_and_whitelists_fields(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(vision.options, "hunting_vision_model", "")
    assert not vision.vision(b"image", 1)
    monkeypatch.setattr(vision.options, "hunting_vision_model", "test")

    def reply(*a, **kw):
        assert kw["follow_redirects"] is False
        data = json.dumps({"gpu": "RTX 4050", "price": "19.800.000", "phone": "0123456789", "cpu": "invent"})
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://example.invalid"),
            json={"choices": [{"message": {"content": data}}]},
        )

    monkeypatch.setattr(httpx, "post", reply)
    monkeypatch.setattr(vision, "local_ocr", lambda *_: ["RTX 4060 16GB RAM 512GB"])
    result = vision.analyse([b"x"], lambda: True, time.monotonic() + 4)[0]
    assert result["conflict"] == ["gpu"] and result["fields"]["gpu"] == "RTX 4060"
    assert "phone" not in result["fields"] and "cpu" not in result["fields"]


def test_context_view_authenticated_escaped(db_session, catalog_fixture, monkeypatch):
    from app.api.routes_ui import router
    from app.db import get_db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "admin_api_token", "test-context")
    result = scan(
        db_session,
        catalog_fixture,
        Page(
            comments=[
                dict(id="1", author_id="12345678", text="<script>bad()</script>"),
                dict(id="2", parent="1", author_id="222222", text="Chào"),
            ]
        ),
    )
    path = "/api/leads/context/" + result["discovered_posts"][0].id
    with TestClient(app) as client:
        assert client.get(path).status_code in (401, 403)
        r = client.get(path, headers={"X-Admin-Token": "test-context"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert "&lt;script&gt;" in r.text and "Trả lời #1" in r.text and "Chủ bài" in r.text


def test_specs_extraction():
    fields = vision.specs("Legion 5 R7000P R7-8845H RTX 4060 RAM 16GB SSD 1TB 165Hz 18.500.000")
    assert set(fields) == set(vision.FIELDS)
    assert vision.specs("Ảnh mờ, không rõ thông tin") == {}


def test_ambiguous_price_is_not_corrected_silently(monkeypatch):
    monkeypatch.setattr(vision, "local_ocr", lambda *_: ["SSD 512GB 18.500.OOO"])
    monkeypatch.setattr(vision, "vision", lambda *_: {})
    r = vision.analyse([b"x"], lambda: True, time.monotonic() + 1)[0]
    assert r["unclear_price"] and "price" not in r["fields"]


def test_known_parent_mismatch_never_counts_as_reply(db_session, catalog_fixture):
    result = scan(db_session, catalog_fixture, Page(photos=["12345678"]))
    post = result["discovered_posts"][0]
    post.external_comment_id = "999"
    db_session.commit()
    assert not GroupPlaywrightDriver().detect_customer_reply_on_comment(
        db_session,
        discovered_post_id=post.id,
        observed_replies=[{"author_id": "12345678", "parent": "998", "text": "Giá bao nhiêu?"}],
    )
    assert not post.has_customer_reply
