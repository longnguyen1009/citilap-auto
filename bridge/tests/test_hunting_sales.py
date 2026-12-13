from dataclasses import replace

import pytest

from app.catalog.adapter import CatalogItem
from app.core.models import Account, FacebookGroup, Task
from app.hunting import advisor, cases
from app.transport import FacebookGroupPipeline


def test_consultation(db_session, catalog_fixture):
    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="3456",
        author_id="127812",
        author_name="An",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert task, (post.intent, post.lead_score, post.rendered_comment_text, post.status)
    assert "nhập liệu" in post.rendered_comment_text
    assert cases.ranked(db_session, "acc_sale_1")[0]["score"] == post.lead_score


@pytest.mark.parametrize(
    "body,kind",
    [
        ("Mình cần bán laptop, giá tốt", "seller"),
        ("Ai sửa laptop không lên nguồn?", "support"),
        ("Cần mua laptop lấy ngay hôm nay", "urgent"),
        ("Phân vân ThinkPad hay Latitude", "compare"),
        ("Thu cũ đổi mới laptop bù tiền", "trade"),
        ("Dell giá này có ổn không?", "price"),
    ],
)
def test_triage(body, kind):
    assert advisor.understand(body, {}).kind == kind


def test_catalog_and_updated_cap():
    item = CatalogItem("A", "Lenovo Legion 5 R7000P", "RTX 4060 / 16GB", 19_000_000, "CON_HANG")
    body = "Cần mua Legion 5 R7000P RTX4060 tầm 20tr"
    need = advisor.understand(body, {"comments": [{"owner": False, "text": "10tr"}]})
    assert need.budget == 20_000_000
    assert advisor.matches(
        need,
        [
            replace(item, status="HET_HANG"),
            replace(item, model_name="Legion 5 Y7000P"),
            replace(item, specs_summary="RTX 4050"),
            item,
        ],
    ) == [item]
    changed = advisor.understand(body, {"comments": [{"owner": True, "text": "Tối đa 18tr"}]})
    assert changed.budget == 18_000_000
    assert not advisor.matches(changed, [item])
    assert sum(advisor.points(changed, False, 3, 80).values()) < sum(
        advisor.points(need, True, 1, 80).values()
    )


@pytest.mark.parametrize(
    "body",
    [
        "Cần tìm laptop tầm 10tr học kế toán có phím số",
        "Cần tìm laptop tối đa 10tr",
        "Cần tìm laptop Legion 5 tầm 20tr",
    ],
)
def test_no_unverified_offer(db_session, catalog_fixture, body):
    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="3456",
        author_id="127812",
        author_name="An",
        content_text=body,
    )
    assert not task and post.status == "SHADOW_LOGGED"
    assert post.recommended_skus_json == "[]" and not any(c.isdigit() for c in post.rendered_comment_text)


def test_one_owner_shared_group_and_transfer(db_session, catalog_fixture):
    db_session.get(FacebookGroup, "grp_sv").assigned_account_id = None
    db_session.get(Account, "acc_sale_2").group_mode = "AI_AUTO"
    db_session.commit()
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)

    def scan(sale, pid):
        return pipeline.process_scanned_post(
            db_session,
            group_id="grp_sv",
            account_id=sale,
            fb_post_id=pid,
            author_id="127812",
            author_name="An",
            content_text="Cần tìm laptop tầm 12tr học kế toán",
        )

    first, task = scan("acc_sale_1", "3456")
    assert task and scan("acc_sale_2", "3456") == (first, None)
    dup, other = scan("acc_sale_2", "3457")
    assert not other and dup.intent == "SKIP:OWNER" and dup.assigned_account_id == "acc_sale_1"
    assert db_session.query(Task).filter_by(type="GROUP_COMMENT").count() == 1
    assert cases.can_transfer(db_session, first)
    assert cases.owner_block(db_session, first, "3456", "127812", "acc_sale_2") == "HUNT_OWNER_CHANGED"
    task.status = "UNCERTAIN"
    db_session.commit()
    assert not cases.can_transfer(db_session, first)


@pytest.mark.parametrize("ids,pending", [([], True), (["456", "457"], False), (["3456"], False), ([], False)])
def test_single_enter_when_unverified(db_session, catalog_fixture, ids, pending):
    from app.core.engine import acquire_account_lock, lease_next_task
    from app.transport.playwright_facebook import GroupPlaywrightDriver

    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="3456",
        author_id="127812",
        author_name="An",
        content_text="Cần tìm laptop tầm 12tr học kế toán",
    )
    lock = acquire_account_lock(db_session, account_id=task.account_id, worker_id="w")
    lease = lease_next_task(db_session, account_id=task.account_id, worker_id="w")

    class Page:
        presses = 0
        body = ""
        url = "https://www.facebook.com/groups/1001/posts/3456/"

        def comment_receipts(self, pid, text):
            return dict(ids=ids if self.presses else [], pending=pending and bool(self.presses))

        def query_selector(self, sel):
            return self

        def inner_text(self, sel):
            return self.body

        def fill(self, text):
            self.body = text

        def press(self, key):
            self.presses += 1

    page = Page()
    result = GroupPlaywrightDriver().execute_group_comment_task(
        db_session,
        task_id=task.id,
        worker_id="w",
        task_lease_generation=lease.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=page,
        catalog_adapter=catalog_fixture,
    )
    assert page.presses == 1 and result == (False, "UNCERTAIN")
    assert post.status == task.status == "UNCERTAIN" and not post.external_comment_id
    assert not lease_next_task(db_session, account_id=task.account_id, worker_id="w")
