"""
S3–S8 Verification Suite:
- S3: GroupPlaywrightDriver GraphQL network response parser (T2) + DOM fallback + <= 15s slice budget + Checkpoint auto-halt + Customer reply detection (F3).
- S4: F6 MediaCacheManager (Google Drive URL conversion, SSRF guard, magic-byte validation rejecting HTML previews, <= 10MB limit) + Group PublishPlan lifecycle (PLANNED -> SUBMITTED -> PENDING_APPROVAL -> APPROVED/REJECTED).
- S5: ChatwootClient API + HMAC-SHA256 webhook signature & replay protection + PersonalMessengerAdapter 3 progressive tiers (N0 Notify -> N1 Read Sync -> N2 Two-Way Reply, with strict `meets_full_two_way_goal == False` for N0/N1) + source attribution tag `src:group:<group_id>`.
- S6: BusinessKPIReport calculator (`Inconclusive` when < 50 Qualified Leads or missing baseline, WON/LOST tagging).
- S8: Phase 2 MessengerAIConsultant (`AI_DRAFT` writes Private Note only and never sends to Facebook; `AI_AUTO` queues version-guarded task or transitions to `WAITING_HUMAN` on closing/negotiation).
"""
from __future__ import annotations

import hashlib
import hmac
import time
from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.catalog.media import MediaCacheManager, is_safe_external_https_url
from app.core.kpi import (
    MessengerAIConsultant,
    compute_business_kpi_report,
    tag_conversation_sales_outcome,
)
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    HandoffState,
    MessengerMode,
    PublishPlanStatus,
    SyncState,
)
from app.transport import FacebookGroupPipeline, MetaPagesPublisher
from app.transport.chatwoot import ChatwootClient, verify_webhook_hmac_signature
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
    extract_post_from_dom_card,
    extract_posts_from_graphql_payload,
)


def test_s3_group_graphql_parser_dom_fallback_checkpoint_and_customer_reply(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    driver = GroupPlaywrightDriver(max_slice_seconds=15.0)

    # 1. T2: Parse Facebook GraphQL response payload (with `for (;;);` prefix)
    raw_graphql = (
        'for (;;);{"data":{"group":{"feed":{"edges":[{"node":{"post_id":"8877665544",'
        '"message":{"text":"Cần tìm laptop tầm 10tr học kế toán có phím số"},'
        '"actors":[{"id":"1000998877","name":"Phạm Minh Tuấn"}],'
        '"wwwURL":"https://www.facebook.com/groups/1001/posts/8877665544",'
        '"creation_time":1732170000,"comment_count":3}}]}}}}'
    )
    posts = extract_posts_from_graphql_payload(raw_graphql)
    assert len(posts) == 1
    assert posts[0].fb_post_id == "8877665544"
    assert posts[0].author_id == "1000998877"
    assert posts[0].author_name == "Phạm Minh Tuấn"
    assert posts[0].extraction_source == "network_graphql"

    # 2. DOM Fallback card with missing stable ID -> fb_post_id is None (triggers UNCERTAIN_ID in pipeline)
    dom_no_id = extract_post_from_dom_card(
        {
            "permalink_href": "https://www.facebook.com/groups/1001/",
            "author_name": "Người Ẩn Danh",
            "text": "Tìm mua máy Dell tầm 12tr",
        }
    )
    assert dom_no_id.fb_post_id is None
    assert dom_no_id.extraction_source == "dom_fallback"

    # 3. Bounded <= 15s scan slice + pipeline integration + customer reply detection
    ok_slice, slice_posts, slice_msg = driver.run_bounded_scan_slice(
        db_session,
        account_id="acc_sale_1",
        current_url="https://www.facebook.com/groups/1001",
        graphql_Payloads=[raw_graphql],
    )
    assert ok_slice is True
    assert slice_msg == "SLICE_COMPLETED"
    assert len(slice_posts) == 1

    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    disc_post, _task = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id=slice_posts[0].fb_post_id,
        author_id=slice_posts[0].author_id,
        author_name=slice_posts[0].author_name,
        content_text=slice_posts[0].content_text,
        post_url=slice_posts[0].post_url,
    )
    assert disc_post.has_customer_reply is False

    # Customer replies on our comment ("Ib mình xem ảnh thật máy Dell nhé") -> detected & qualified!
    replied = driver.detect_customer_reply_on_comment(
        db_session,
        discovered_post_id=disc_post.id,
        observed_replies=[
            {"author_id": "1000998877", "text": "Ib mình xem ảnh thật máy Dell nhé"}
        ],
    )
    assert replied is True
    db_session.refresh(disc_post)
    assert disc_post.has_customer_reply is True

    # 4. Checkpoint detection immediately halts slice and transitions account to NEEDS_HUMAN_AUTH
    ok_cp, cp_posts, cp_msg = driver.run_bounded_scan_slice(
        db_session,
        account_id="acc_sale_1",
        current_url="https://www.facebook.com/checkpoint/1501092823525282/",
        page_text_snippet="Xác nhận danh tính của bạn",
    )
    assert ok_cp is False
    assert cp_msg == "HALTED_CHECKPOINT_DETECTED"
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1.status == AccountStatus.NEEDS_HUMAN_AUTH.value
    assert acc1.stop_flag is True


def test_s4_f6_media_cache_ssrf_magic_bytes_and_publish_plan_approval_lifecycle(
    db_session: Session, catalog_fixture: CatalogAdapter, tmp_path
):
    media_mgr = MediaCacheManager(cache_dir=tmp_path / "media_cache")

    # 1. SSRF Guard blocks localhost / private IPs / non-HTTPS
    safe_http, _ = is_safe_external_https_url("http://images.citilap.vn/a.jpg")
    assert safe_http is False
    safe_local, _ = is_safe_external_https_url("https://127.0.0.1/secret.jpg")
    assert safe_local is False
    safe_internal, _ = is_safe_external_https_url("https://192.168.1.50/admin.png")
    assert safe_internal is False

    # 2. Reject HTML preview page masquerading as an image URL (e.g. unshared Google Drive HTML login page)
    html_bytes = b"<!DOCTYPE html><html><body>Google Drive - Sign in</body></html>"
    ok_html, _, reason_html = media_mgr.validate_and_cache_bytes(
        sku="CL-DL-7420-02",
        source_url="https://drive.google.com/file/d/1AbCdEfGhIjKl/view",
        raw_bytes=html_bytes,
    )
    assert ok_html is False
    assert "INVALID_IMAGE_MAGIC_BYTES_OR_HTML_PREVIEW" in reason_html

    # 3. Valid JPEG magic bytes from Google Drive preview link -> auto-normalized & cached
    valid_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    cached_files, errs = media_mgr.fetch_and_cache_sku_images(
        sku="CL-DL-7420-02",
        image_urls=["https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view?usp=sharing"],
        fetcher=lambda url: valid_jpeg,
    )
    assert len(errs) == 0
    assert len(cached_files) == 1
    assert "uc?export=download&id=1AbCdEfGhIjKlMnOpQrStUvWxYz" in cached_files[0].normalized_url
    assert cached_files[0].local_path.exists()

    # 4. PublishPlan Group approval lifecycle (PLANNED -> SUBMITTED -> PENDING_APPROVAL -> APPROVED)
    publisher = MetaPagesPublisher()
    plan, _ = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",  # acc_sale_1 is assigned to grp_sv
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    assert plan.status == PublishPlanStatus.PLANNED.value

    driver = GroupPlaywrightDriver()
    driver.update_publish_plan_approval_state(
        db_session, plan_id=plan.id, dom_state=PublishPlanStatus.PENDING_APPROVAL.value
    )
    db_session.refresh(plan)
    assert plan.status == PublishPlanStatus.PENDING_APPROVAL.value

    driver.update_publish_plan_approval_state(
        db_session,
        plan_id=plan.id,
        dom_state=PublishPlanStatus.APPROVED.value,
        external_post_id="fb_group_post_777",
    )
    db_session.refresh(plan)
    assert plan.status == PublishPlanStatus.APPROVED.value
    assert plan.external_post_id == "fb_group_post_777"


def test_s5_chatwoot_hmac_and_personal_messenger_n0_n1_n2_tiers(db_session: Session):
    # 1. Webhook HMAC-SHA256 (Chatwoot >= v4.11.2 `{timestamp}.{raw_body}` signing) & Replay protection
    raw = b'{"event":"message_created","content":"Hello"}'
    secret = "citilap_webhook_secret"
    now_ts = str(int(time.time()))
    valid_sig = (
        "sha256="
        + hmac.new(secret.encode("utf-8"), f"{now_ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    )

    ok_sig, _ = verify_webhook_hmac_signature(
        raw_body=raw, signature_header=valid_sig, secret=secret, timestamp_header=now_ts
    )
    assert ok_sig is True

    bad_sig, reason_bad = verify_webhook_hmac_signature(
        raw_body=raw, signature_header="sha256=deadbeef", secret=secret, timestamp_header=now_ts
    )
    assert bad_sig is False
    assert reason_bad == "INVALID_HMAC_SIGNATURE"

    # Replaying an old signature with a newly forged timestamp must fail because timestamp is signed
    forged_ts = str(int(time.time()) + 5)
    forged_ok, forged_reason = verify_webhook_hmac_signature(
        raw_body=raw, signature_header=valid_sig, secret=secret, timestamp_header=forged_ts
    )
    assert forged_ok is False
    assert forged_reason == "INVALID_HMAC_SIGNATURE"

    old_ts = str(int(time.time()) - 999)
    old_sig = (
        "sha256="
        + hmac.new(secret.encode("utf-8"), f"{old_ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    )
    replay_ok, reason_replay = verify_webhook_hmac_signature(
        raw_body=raw, signature_header=old_sig, secret=secret, timestamp_header=old_ts
    )
    assert replay_ok is False
    assert "REPLAY_REJECTED" in reason_replay

    # 2. Personal Messenger N0 vs N1 vs N2 tiers & source attribution `src:group:grp_sv`
    cw_client = ChatwootClient(dry_run=True)

    n0 = PersonalMessengerAdapter(tier=PersonalMessengerTier.N0_NOTIFY_ONLY, chatwoot_client=cw_client)
    assert n0.meets_full_two_way_goal is False
    res_n0 = n0.handle_observed_dom_message(
        db_session,
        account_id="acc_sale_1",
        external_thread_id="th_n0_1",
        external_msg_id="m_n0_1",
        content_text="Mình hỏi máy từ Group",
    )
    assert res_n0["status"] == "N0_NOTIFIED_ONLY"
    assert res_n0["meets_full_two_way_goal"] is False

    n1 = PersonalMessengerAdapter(
        tier=PersonalMessengerTier.N1_READ_SYNC_CHATWOOT, chatwoot_client=cw_client
    )
    assert n1.meets_full_two_way_goal is False  # Per file 08: N1 is read-only, never claims 2-way pass!
    res_n1 = n1.handle_observed_dom_message(
        db_session,
        account_id="acc_sale_1",
        external_thread_id="th_n1_1",
        external_msg_id="m_n1_1",
        content_text="Mình thấy comment của bạn trong Chợ Laptop Sinh Viên",
        source_group_id="grp_sv",
    )
    assert res_n1["status"] == "INGESTED_INBOUND"
    assert res_n1["meets_full_two_way_goal"] is False
    conv_n1 = db_session.get(Conversation, res_n1["conversation_id"])
    assert conv_n1.source_tag == "src:group:grp_sv"

    n2 = PersonalMessengerAdapter(tier=PersonalMessengerTier.N2_TWO_WAY_REPLY, chatwoot_client=cw_client)
    assert n2.meets_full_two_way_goal is True


def test_s6_s8_kpi_inconclusive_rule_and_phase2_messenger_ai_draft_vs_auto(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    cw_client = ChatwootClient(dry_run=True)
    consultant = MessengerAIConsultant(
        catalog_adapter=catalog_fixture, chatwoot_client=cw_client
    )

    # 1. Create a conversation in AI_DRAFT mode -> writes Private Note in Chatwoot, creates 0 Facebook tasks
    acc1 = db_session.get(Account, "acc_sale_1")
    acc1.messenger_mode = MessengerMode.AI_DRAFT.value
    conv_draft = Conversation(
        id="conv_p2_draft",
        channel_type="PERSONAL",
        account_id="acc_sale_1",
        external_thread_id="th_p2_draft",
        chatwoot_conversation_id=2001,
        source_tag="src:group:grp_sv",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv_draft)
    db_session.commit()

    out_draft = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv_draft.id,
        customer_text="Ngân sách mình 12tr cần tìm máy Dell Latitude học kế toán",
    )
    assert out_draft["action"] == "AI_DRAFT_PRIVATE_NOTE_CREATED"
    assert out_draft["task_id"] is None
    assert len(cw_client.history) == 1
    assert cw_client.history[0].private is True
    assert "12.000.000đ" in cw_client.history[0].payload["content"]

    # 2. Conversation in Phase 2 AI_AUTO mode -> normal inquiry queues version-guarded AI task
    conv_auto = Conversation(
        id="conv_p2_auto",
        channel_type="PERSONAL",
        account_id="acc_sale_2",  # acc_sale_2 has messenger_mode=AI_AUTO
        external_thread_id="th_p2_auto",
        chatwoot_conversation_id=2002,
        source_tag="src:group:grp_sv",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv_auto)
    db_session.commit()

    out_auto = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv_auto.id,
        customer_text="Tầm 12tr có máy Dell nào sẵn hàng không shop?",
    )
    assert out_auto["action"] == "AI_AUTO_TASK_QUEUED"
    assert out_auto["task_id"] is not None

    # 3. Customer asks to close order / negotiate deep discount ("chốt đơn ship cod bớt thêm") -> transitions to WAITING_HUMAN!
    out_handoff = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv_auto.id,
        customer_text="Ok mình chốt đơn chiếc này nhé, ship cod cho mình, có bớt thêm không?",
    )
    assert out_handoff["action"] == "HANDOFF_TO_WAITING_HUMAN"
    assert out_handoff["task_id"] is None
    db_session.refresh(conv_auto)
    assert conv_auto.handoff_state == HandoffState.WAITING_HUMAN.value
    assert conv_auto.handoff_version == 2

    # 4. Tag conversation outcome WON + compute Business KPI Report
    tag_conversation_sales_outcome(
        db_session,
        conversation_id=conv_auto.id,
        outcome="WON",
        order_code="ORD-2026-001",
        chatwoot_client=cw_client,
    )
    kpi_rep = compute_business_kpi_report(db_session, baseline_sales_qualified_leads_30d=40)
    assert kpi_rep.won_orders_count == 1
    assert kpi_rep.confirmed_group_source_leads >= 2
    # Since total sample < 50 Qualified Leads, must report INCONCLUSIVE per 08-validation-and-rollout.md §2
    assert kpi_rep.baseline_comparison_status == "INCONCLUSIVE"
    assert kpi_rep.inconclusive_reason is not None


def test_fallback_handoff_cannot_overwrite_a_sale_takeover(db_session, catalog_fixture, monkeypatch):
    conv = Conversation(
        id="conv_concurrent_takeover", channel_type="PERSONAL", account_id="acc_sale_2",
        external_thread_id="peer_takeover", handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1, context_version=1, sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.commit()
    consultant = MessengerAIConsultant(catalog_adapter=catalog_fixture)

    def takeover_during_generation(session, **kwargs):
        session.query(Conversation).filter_by(id=conv.id).update(
            {"handoff_state": HandoffState.HUMAN_ACTIVE.value, "handoff_version": 2},
            synchronize_session=False,
        )
        return True, {"need_handoff": True}, "ok"

    monkeypatch.setattr(consultant.ai, "execute_stateless_workflow", takeover_during_generation)
    result = consultant.handle_customer_turn(db_session, conversation_id=conv.id, customer_text="Chốt đơn")
    assert result == {"action": "STALE_CONTEXT", "task_id": None}
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert conv.handoff_version == 2
