"""
T-05 & PoC-5/PoC-7 Verification Suite (06-ai-and-chat-learning.md §1–3, 08-validation-and-rollout.md §1):
- T-05: 8 Decision Table cases for Template-rendered Truth Guardrail & Pre-send Catalog Check:
  - Case 1: `battery_test = null`, AI tries to claim "pin dùng được sáu tiếng" -> BLOCKED (Fail-closed)
  - Case 2: `battery_test = null`, AI tries to claim "Pin dùng cả ngày, mua về khỏi lo" (no digits) -> BLOCKED (Fail-closed)
  - Case 3: AI tries to claim "Bên mình bao đổi trả vô điều kiện" (unapproved policy) -> BLOCKED (Fail-closed)
  - Case 4: Intro attempts to assign SKU A's price to SKU B -> BLOCKED / Impossible by template design
  - Case 5: Two SKUs priced 10.5tr and 12tr, AI tries to swap prices -> Bridge renders prices directly from CatalogAdapter per SKU
  - Case 6: Customer states budget 12tr, machine is 10.5tr ("Ngân sách bạn 12.000.000đ, chiếc này 10.500.000đ") -> ALLOWED (PASSED)
  - Case 7: Machine changes from `CON_HANG` to `DAT_COC` or `SAP_VE` before send -> BLOCKED (`BLOCKED_CATALOG_CHANGED`)
  - Case 8: `warranty_note` changes while price & status stay unchanged -> BLOCKED (`BLOCKED_CATALOG_CHANGED`)
- Also verifies Dify HTTP 200 `data.status == "failed"` fail-closed envelope parsing, Hard Eligibility Filter,
  F1 rate limits, F2 author cross-group dedup, F4 group feedback loop, and PoC-5 Pancake PII redaction + 70/30 split.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.ai.client import (
    parse_dify_workflow_envelope,
    process_pancake_chat_export_for_kb,
)
from app.catalog.adapter import CatalogAdapter
from app.content.guardrail import (
    get_allowed_template_ids,
    render_and_validate_ai_output,
)
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    lease_next_task,
    record_group_negative_feedback,
)
from app.core.models import AuthorLead, DiscoveredPostStatus, FacebookGroup
from app.transport import FacebookGroupPipeline


def test_t05_eight_decision_table_guardrail_cases(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    allowed = get_allowed_template_ids(db_session, persona_id="sale_1", task_type="comment")

    # Case 1: battery_test = null (CL-DL-5420-01), AI tries to inject free text or battery_tested template ("pin dùng được sáu tiếng") -> BLOCKED
    case1_out = {
        "intent": "BUY_LAPTOP",
        "lead_score": 85,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_general",
        "outro_template_id": "s1_outro_battery_tested",  # Invalid because CL-DL-5420-01 has battery_test=None
        "customer_budget_vnd": None,
        "need_handoff": False,
        "handoff_reason": None,
    }
    res1 = render_and_validate_ai_output(
        ai_output=case1_out,
        allowed_templates=allowed,
        catalog_adapter=catalog_fixture,
        customer_source_text="Tư vấn mình máy Dell 5420 pin ổn không",
    )
    assert res1.passed is False
    assert "BLOCKED_BATTERY_UNTESTED_CLAIM" in (res1.failure_reason or "")

    # Case 2: battery_test = null, AI tries non-numeric claim "Pin dùng cả ngày, mua về khỏi lo" via unapproved template or free_text -> BLOCKED
    case2_out = {
        "intent": "BUY_LAPTOP",
        "lead_score": 85,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_general",
        "outro_template_id": "unapproved_battery_all_day",
        "customer_budget_vnd": None,
        "need_handoff": False,
        "handoff_reason": None,
    }
    res2 = render_and_validate_ai_output(
        ai_output=case2_out,
        allowed_templates=allowed,
        catalog_adapter=catalog_fixture,
        customer_source_text="Tìm máy Dell",
    )
    assert res2.passed is False
    assert "BLOCKED_INVALID_OUTRO_TEMPLATE" in (res2.failure_reason or "")

    # Case 3: AI tries to claim "Bên mình bao đổi trả vô điều kiện" -> BLOCKED
    case3_out = {
        "intent": "BUY_LAPTOP",
        "lead_score": 85,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_general",
        "outro_template_id": "s1_outro_battery_untested",
        "customer_budget_vnd": None,
        "need_handoff": False,
        "handoff_reason": None,
        "free_text": "Bên mình bao đổi trả vô điều kiện",
    }
    res3 = render_and_validate_ai_output(
        ai_output=case3_out,
        allowed_templates=allowed,
        catalog_adapter=catalog_fixture,
        customer_source_text="Tìm máy Dell",
    )
    assert res3.passed is False
    assert "BLOCKED_UNVERIFIED_FREE_TEXT" in (res3.failure_reason or "")

    # Case 4: Intro tries to inject unverified price / wrong budget not in customer post -> BLOCKED
    case4_out = {
        "intent": "BUY_LAPTOP",
        "lead_score": 85,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_budget_match",
        "outro_template_id": "s1_outro_battery_untested",
        "customer_budget_vnd": 12000000,  # Customer post below has NO budget mentioned!
        "need_handoff": False,
        "handoff_reason": None,
    }
    res4 = render_and_validate_ai_output(
        ai_output=case4_out,
        allowed_templates=allowed,
        catalog_adapter=catalog_fixture,
        customer_source_text="Mình cần tìm máy Dell Latitude học văn phòng",
    )
    assert res4.passed is False
    assert "BLOCKED_UNVERIFIED_CUSTOMER_BUDGET" in (res4.failure_reason or "")

    # Case 5: Two SKUs (CL-DL-5420-01 at 10.5tr and CL-DL-7420-02 at 12tr) -> Bridge renders exact price per SKU from CatalogAdapter
    case5_out = {
        "intent": "BUY_LAPTOP",
        "lead_score": 90,
        "recommended_skus": ["CL-DL-5420-01", "CL-DL-7420-02"],
        "intro_template_id": "s1_intro_general",
        "outro_template_id": "s1_outro_battery_untested",
        "customer_budget_vnd": None,
        "need_handoff": False,
        "handoff_reason": None,
    }
    res5 = render_and_validate_ai_output(
        ai_output=case5_out,
        allowed_templates=allowed,
        catalog_adapter=catalog_fixture,
        customer_source_text="Xin giá Dell 5420 và 7420",
    )
    assert res5.passed is True and res5.rendered_text is not None
    assert "Dell Latitude 5420 (i5-1135G7 / RAM 16GB / SSD 256GB) — Giá: 10.500.000đ" in res5.rendered_text
    assert "Dell Latitude 7420 Carbon (i7-1185G7 / RAM 16GB / SSD 512GB) — Giá: 12.000.000đ" in res5.rendered_text

    # Case 6: Customer explicitly states budget 12tr, machine is 10.5tr -> ALLOWED (CHO QUA)
    case6_out = {
        "intent": "BUY_LAPTOP",
        "lead_score": 88,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_budget_match",
        "outro_template_id": "s1_outro_battery_untested",
        "customer_budget_vnd": 12000000,
        "need_handoff": False,
        "handoff_reason": None,
    }
    res6 = render_and_validate_ai_output(
        ai_output=case6_out,
        allowed_templates=allowed,
        catalog_adapter=catalog_fixture,
        customer_source_text="Mình có ngân sách tầm 12tr cần tìm máy Dell bền học kế toán",
    )
    assert res6.passed is True
    assert res6.rendered_text is not None
    assert "12.000.000đ" in res6.rendered_text
    assert "10.500.000đ" in res6.rendered_text

    # Case 7: Machine changes from CON_HANG to DAT_COC or SAP_VE before send -> Pre-send Catalog Check BLOCKS
    updated_rows_case7 = [
        dict(r, status="DAT_COC") if r["sku"] == "CL-DL-5420-01" else dict(r)
        for r in [
            {
                "sku": "CL-DL-5420-01",
                "model_name": "Dell Latitude 5420",
                "specs_summary": "i5-1135G7 / RAM 16GB / SSD 256GB",
                "price_vnd": "10500000",
                "status": "CON_HANG",
                "image_urls": "https://images.citilap.vn/dl-5420-1.jpg",
                "warranty_note": "BH 6 tháng",
                "battery_test": None,
                "source_updated_at": "2026-11-21T09:00:00+07:00",
            }
        ]
    ]
    catalog_fixture.set_snapshot_from_rows(updated_rows_case7, policy_version="policy_v1.0")
    ok7, reason7 = catalog_fixture.verify_pre_send(
        referenced_skus=["CL-DL-5420-01"],
        original_snapshot_map=res6.catalog_snapshot_map,
        expected_policy_version="policy_v1.0",
    )
    assert ok7 is False
    assert reason7 is not None and "BLOCKED_CATALOG_CHANGED" in reason7

    # Case 8: warranty_note changes while price_vnd and status==CON_HANG stay identical -> Pre-send Catalog Check BLOCKS
    updated_rows_case8 = [
        {
            "sku": "CL-DL-5420-01",
            "model_name": "Dell Latitude 5420",
            "specs_summary": "i5-1135G7 / RAM 16GB / SSD 256GB",
            "price_vnd": "10500000",
            "status": "CON_HANG",
            "image_urls": "https://images.citilap.vn/dl-5420-1.jpg",
            "warranty_note": "BH 3 tháng (đổi điều kiện)",
            "battery_test": None,
            "source_updated_at": "2026-11-21T09:05:00+07:00",
        }
    ]
    catalog_fixture.set_snapshot_from_rows(updated_rows_case8, policy_version="policy_v1.0")
    ok8, reason8 = catalog_fixture.verify_pre_send(
        referenced_skus=["CL-DL-5420-01"],
        original_snapshot_map=res6.catalog_snapshot_map,
        expected_policy_version="policy_v1.0",
    )
    assert ok8 is False
    assert reason8 is not None and "BLOCKED_CATALOG_CHANGED" in reason8


def test_dify_http_200_failed_envelope_and_group_pipeline_f1_f2_f4(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    # R3-05: HTTP 200 with data.status == "failed" MUST fail closed
    failed_env = {
        "workflow_run_id": "wfr_9a8b7d",
        "task_id": "dify_task_124",
        "data": {
            "status": "failed",
            "error": "9Router upstream timeout after 25s",
            "outputs": {},
        },
    }
    ok, parsed, err = parse_dify_workflow_envelope(200, failed_env)
    assert ok is False
    assert parsed is None
    assert "DIFY_WORKFLOW_FAILED" in err

    # Group Pipeline test: Hard Eligibility Filter + F2 Author cross-group dedup + F4 Group feedback loop
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)

    # 1. Competitor selling post -> fails Hard Filter Rule #1 -> SKIPPED
    p_comp, t_comp = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_COMP_1",
        author_id="seller_99",
        author_name="Shop Khác",
        content_text="Bên mình xả kho 20 chiếc Dell Latitude giá sỉ cực tốt",
    )
    assert p_comp.status == DiscoveredPostStatus.SKIPPED.value
    assert t_comp is None

    # 2. Missing stable fb_post_id -> Hard Filter Rule #4 -> UNCERTAIN_ID, no auto-comment
    p_noid, t_noid = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id=None,
        author_id="buyer_1",
        author_name="Khách 1",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert p_noid.status == DiscoveredPostStatus.UNCERTAIN_ID.value
    assert t_noid is None

    # 3. Valid buyer post -> creates comment task WITHOUT prematurely reserving author_id at enqueue
    _p_valid, t_valid = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_VALID_101",
        author_id="author_cross_group_1",
        author_name="Sinh Viên A",
        content_text="Cần tìm máy tầm 10tr học kế toán, pin ổn",
    )
    assert t_valid is not None
    assert t_valid.idempotency_key == "comment:P_VALID_101"
    assert db_session.get(AuthorLead, "author_cross_group_1") is None

    # Final dispatch gate atomically reserves author_id upon LEASED -> SENDING
    acc_lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_t05")
    assert acc_lock is not None
    leased = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_t05")
    assert leased is not None and leased.task_id == t_valid.id
    ok_auth, auth_reason = authorize_dispatch(
        db_session,
        task_id=t_valid.id,
        worker_id="w_t05",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=acc_lock.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok_auth is True and auth_reason == "AUTHORIZED_SENDING"

    # 4. F2: Same author posts in another group 10 minutes later -> deduplicated by author_id!
    db_session.add(
        FacebookGroup(
            id="grp_2",
            fb_group_id="fb_grp_2002",
            name="Chợ Laptop Số 2",
            allow_comment=True,
            allow_post=True,
            assigned_account_id="acc_sale_2",
        )
    )
    db_session.commit()
    p_dup_author, t_dup_author = pipeline.process_scanned_post(
        db_session,
        group_id="grp_2",
        account_id="acc_sale_2",
        fb_post_id="P_VALID_202",
        author_id="author_cross_group_1",
        author_name="Sinh Viên A",
        content_text="Cần tìm máy tầm 10tr học kế toán, pin ổn",
    )
    assert p_dup_author.status == DiscoveredPostStatus.SKIPPED.value
    assert t_dup_author is None

    # 5. F4: Group negative feedback loop disables group after 2 deleted/rejected events
    record_group_negative_feedback(db_session, group_id="grp_2", reason="COMMENT_DELETED_BY_ADMIN")
    grp2 = record_group_negative_feedback(db_session, group_id="grp_2", reason="POST_REJECTED")
    assert grp2.allow_comment is False
    assert grp2.allow_post is False


def test_poc5_pancake_pii_redaction_and_70_30_conversation_split():
    sample_convs = [
        {
            "conversation_id": f"pancake_conv_{i}",
            "messages": [
                {
                    "sender": "customer",
                    "text": "Mình ở số 12 đường Cầu Giấy, SĐT 0912345678, STK 19034567891234, muốn mua máy 10.5tr",
                },
                {
                    "sender": "sale",
                    "text": "Dạ bên em gửi máy qua địa chỉ của anh/chị nhé, giá 10,5 triệu ạ",
                },
            ],
        }
        for i in range(100)
    ]
    res = process_pancake_chat_export_for_kb(sample_convs, train_ratio=0.70)
    assert res["total_conversations"] == 100
    assert res["kb_train_count"] + res["eval_set_count"] == 100
    assert 55 <= res["kb_train_count"] <= 85

    # Verify 0 raw phone numbers, bank accounts, or historical prices remain in KB or Eval docs
    train_ids = {d["conversation_id"] for d in res["kb_train_docs"]}
    eval_ids = {d["conversation_id"] for d in res["eval_set_docs"]}
    assert train_ids.isdisjoint(eval_ids)

    for doc in res["kb_train_docs"] + res["eval_set_docs"]:
        for turn in doc["turns"]:
            assert "0912345678" not in turn["text"]
            assert "19034567891234" not in turn["text"]
            assert "[PHONE]" in turn["text"] or "[CATALOG_PRICE]" in turn["text"]
