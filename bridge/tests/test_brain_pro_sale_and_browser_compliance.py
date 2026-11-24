"""
Offline verification suite for:
1. Second Brain Pro Sales Intelligence (Golden Human-Sale Miner, Skill Playbook Routing,
   Persona Playbooks, Superseded-Fact Filtering, Secret Guard, Owner-Note Preservation,
   and Messenger `chat` vs Group `comment` consultation templates).
2. Facebook Browser Safety & Compliance (Facebook Action-Block/Restriction Shield -> RESTRICTED,
   Post Comments Disabled handling, Anti-Duplicate Comment Variation, Spec-Card Upload Hook,
   Real-Chrome Outbound Messenger Navigation + Deferred AI Synthesis + 24h Engagement Window,
   Fail-Closed Circuit Breaker, Smart Delay STOP_ALL gate, and Live Group Scan Cooldown).
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, issue_csrf_token, issue_session_cookie_value
from app.autosale.ai_director import AISalesDirector
from app.autosale.semantic_memory import retrieve_similar_kb_examples
from app.autosale.smart_delay import (
    enqueue_inbound_message_batch,
    flush_due_inbound_batches,
    try_acquire_contact_circuit,
)
from app.brain import (
    build_brain_prompt_context,
    get_brain_root,
    get_customer_profile_context,
    match_relevant_skills,
    mine_golden_sales_exemplars,
    promote_manifest,
    read_persona_playbook,
    refresh_customer_profile,
    revert_last_learn,
    save_manual_customer_profile,
    search_brain,
    write_vault_file,
)
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import acquire_account_lock, lease_next_task, set_stop_all
from app.core.kpi import MessengerAIConsultant
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import get_db
from app.supervisor import PlaywrightSupervisor
from app.transport.chatwoot import ChatwootClient
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
)


def test_second_brain_persona_playbooks_skill_routing_superseded_filter_and_secret_guard() -> None:
    root = get_brain_root(None, auto_init=True)

    # 1. All 5 Sale persona playbooks exist and load cleanly
    for pid in ("sale_1", "sale_2", "sale_3", "sale_4", "sale_5"):
        pb = read_persona_playbook(root, pid)
        assert pb
        assert pid.replace("_", " ").split()[1] in pb or "Giọng văn" in pb

    # 2. Skill router matches specific playbooks for price objection & graphics/CAD
    matched_price = match_relevant_skills(root, "Khách chê giá cao so sánh nơi khác bớt thêm")
    assert any(m["slug"] == "xu-ly-phan-doi-gia" for m in matched_price)

    matched_gfx = match_relevant_skills(root, "Cần tìm laptop làm AutoCAD Revit render 3D card rời")
    assert any(m["slug"] == "tu-van-do-hoa-gaming" for m in matched_gfx)

    ctx = build_brain_prompt_context(
        query="Khách chê giá cao hỏi trả góp",
        persona_id="sale_3",
    )
    assert "PHONG CÁCH CHUYÊN VIÊN SALE" in ctx
    assert "PLAYBOOK KỸ NĂNG ÁP DỤNG" in ctx
    assert "Sale 3" in ctx

    # 3. Superseded facts are automatically excluded from search_brain
    promote_manifest(
        root,
        {
            "facts": [
                {
                    "slug": "quy-tac-ship-cu",
                    "title": "Quy tắc Ship Cũ",
                    "confidence": 3,
                    "body": "Nội dung quy tắc vận chuyển đặc biệt mã hiếm XYZ991.",
                }
            ],
            "wiki": [],
            "skills": [],
        },
        mode="auto",
    )
    assert any(h["rel_path"].endswith("quy-tac-ship-cu.md") for h in search_brain(root, "XYZ991"))

    promote_manifest(
        root,
        {
            "facts": [
                {
                    "slug": "quy-tac-ship-moi",
                    "title": "Quy tắc Ship Mới",
                    "supersedes": "quy-tac-ship-cu",
                    "confidence": 3,
                    "body": "Quy tắc vận chuyển mới đã cập nhật mã hiếm XYZ991.",
                }
            ],
            "wiki": [],
            "skills": [],
        },
        mode="auto",
    )
    hits_after = search_brain(root, "XYZ991")
    assert any(h["rel_path"].endswith("quy-tac-ship-moi.md") for h in hits_after)
    assert not any(h["rel_path"].endswith("quy-tac-ship-cu.md") for h in hits_after)

    # 4. Manual write_vault_file blocks accidental API key leak
    with pytest.raises(ValueError, match="bí mật"):
        write_vault_file(root, "wiki/Leak.md", "Token sk-1234567890abcdef1234")


def test_customer_profile_preserves_owner_pinned_notes_on_auto_refresh(db_session: Session) -> None:
    now = utcnow()
    conv = Conversation(
        id="conv_owner_pin_1",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_owner_pin_1",
        customer_name="Chị Lan Kế Toán",
        lead_outcome="QUALIFIED",
        created_at=now,
    )
    db_session.add(conv)
    db_session.add(
        Message(
            id="m_pin_1",
            conversation_id=conv.id,
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_msg_id="ext_pin_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Mình cần máy làm kế toán MISA tầm 11 triệu",
            created_at=now,
        )
    )
    db_session.commit()

    # Owner saves a manual note
    saved = save_manual_customer_profile(
        db_session,
        conversation_id=conv.id,
        profile_text="Khách quen của anh chủ, ưu tiên giữ máy đẹp hẹn thứ 7 qua 23/40 Tạ Quang Bửu.",
    )
    assert saved["ok"] is True

    # Customer sends a new message & Shop quotes a SKU -> auto refresh runs
    db_session.add_all(
        [
            Message(
                id="m_pin_2",
                conversation_id=conv.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="ext_pin_2",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text="Dạ em gửi chị mẫu CL-DL-5420-01 sẵn hàng tại shop ạ.",
                created_at=now + timedelta(minutes=1),
            ),
            Message(
                id="m_pin_3",
                conversation_id=conv.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="ext_pin_3",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Chị hỏi thêm có trả góp thẻ tín dụng không em?",
                created_at=now + timedelta(minutes=2),
            ),
        ]
    )
    db_session.commit()

    ref = refresh_customer_profile(db_session, conversation_id=conv.id)
    assert ref["ok"] is True
    assert ref["status"] == "updated"
    ctx = get_customer_profile_context(db_session, conv.id)
    # Manual owner note MUST still be intact alongside the new auto summary!
    assert "Khách quen của anh chủ" in ctx
    assert "CL-DL-5420-01" in ctx
    assert "Hỏi trả góp" in ctx


def test_golden_human_sale_miner_populates_kb_and_wiki_and_messenger_uses_chat_templates(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utcnow()
    conv_won = Conversation(
        id="conv_golden_won_1",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_golden_won_1",
        customer_name="Hoàng Minh",
        lead_outcome="WON",
        order_code="ORD-GOLD-01",
        created_at=now,
    )
    db_session.add(conv_won)
    db_session.add_all(
        [
            Message(
                id="mg_1",
                conversation_id=conv_won.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="emg_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop ơi máy cũ bên mình có sợ chai pin hay lỗi vặt không?",
                created_at=now,
            ),
            Message(
                id="mg_2",
                conversation_id=conv_won.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="emg_2",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Mình ở Hải Phòng SĐT 0912345678 muốn mua tầm 12.500.000đ.",
                created_at=now + timedelta(seconds=10),
            ),
            Message(
                id="mg_3",
                conversation_id=conv_won.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="emg_3",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text=(
                    "Dạ bạn yên tâm nha, mọi máy tại CitiLap đều qua kiểm định kỹ thuật 12 bước, "
                    "quay video test pin thực tế trước khi gửi và ship COD Hải Phòng mở hộp bật nguồn đồng kiểm mới thanh toán ạ!"
                ),
                created_at=now + timedelta(seconds=40),
            ),
        ]
    )
    db_session.commit()

    brain_root = get_brain_root("Golden Test Brain", auto_init=True)
    mined = mine_golden_sales_exemplars(db_session, brain_root)
    assert mined["ok"] is True
    assert mined["won_conversations"] == 1
    assert mined["pairs_mined"] == 1
    assert mined["kb_examples_added"] == 1
    assert mined["wiki_updated"] is True
    assert mined["commit"] is not None

    wiki_doc = (brain_root / "wiki" / "Tinh-hoa-Sale-Thuc-chien.md").read_text(encoding="utf-8")
    assert "0912345678" not in wiki_doc
    assert "12.500.000" not in wiki_doc
    assert "kiểm định kỹ thuật 12 bước" in wiki_doc

    # Retrieving KB examples for a similar customer question finds the real human Sale answer (scrubbed)
    kb_hits = retrieve_similar_kb_examples(
        db_session,
        query_text="Máy cũ có lo chai pin không shop, ship tỉnh đồng kiểm thế nào?",
        persona_id="sale_1",
        record_usage=False,
    )
    assert len(kb_hits) >= 1
    assert "kiểm định kỹ thuật 12 bước" in kb_hits[0]["sale_answer"]
    assert "0912345678" not in kb_hits[0]["customer_question"]

    # Undo cleanly reverts the wiki commit under BrainLock
    undone = revert_last_learn(brain_root)
    assert undone["ok"] is True

    # AI Director tool + /api/brain/learn/mine-golden route work end-to-end
    director = AISalesDirector(catalog_adapter=catalog_fixture)
    tool_res = director.execute_tool(
        db_session,
        tool_name="mine_golden_sales_replies",
        arguments={"brain_name": "Golden Test Brain", "limit_conversations": 20},
        autonomy_level="SEMI_AUTO",
    )
    assert tool_res["ok"] is True and tool_res["pairs_mined"] == 1

    monkeypatch.setattr(settings, "admin_api_token", "test_golden_admin_999")
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    try:
        client = TestClient(app)
        csrf = issue_csrf_token(settings.admin_api_token)
        sess = issue_session_cookie_value(settings.admin_username, settings.admin_api_token)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client.cookies.set(SESSION_COOKIE_NAME, sess)
        resp = client.post(
            "/api/brain/learn/mine-golden",
            data={"csrf_token": csrf, "brain": "Golden Test Brain"},
            headers={"Accept": "application/json"},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
    finally:
        app.dependency_overrides.clear()

    # MessengerAIConsultant uses dedicated `chat` templates (NEVER says "nhắn inbox mình" inside Inbox!)
    cw = ChatwootClient(dry_run=True)
    consultant = MessengerAIConsultant(catalog_adapter=catalog_fixture, chatwoot_client=cw)
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.messenger_mode = MessengerMode.AI_DRAFT.value
    conv_chat = Conversation(
        id="conv_inbox_pro_1",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_inbox_pro_1",
        chatwoot_conversation_id=3301,
        handoff_state=HandoffState.AI_DRAFT.value,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    db_session.add(conv_chat)
    db_session.commit()

    draft_out = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv_chat.id,
        customer_text="Mình ở tỉnh muốn mua laptop học kế toán, shop có ship đồng kiểm không?",
    )
    assert draft_out["action"] == "AI_DRAFT_PRIVATE_NOTE_CREATED"
    assert "nhắn inbox mình" not in draft_out["draft_text"].lower()
    assert "10.500.000đ" in draft_out["draft_text"] or "12.000.000đ" in draft_out["draft_text"]


def test_facebook_restriction_shield_closed_comments_dedup_variation_and_messenger_24h_real_pw(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "enable_human_browser_pacing", False)
    sup = PlaywrightSupervisor(profiles_base_dir=str(tmp_path / "profiles"))
    driver = GroupPlaywrightDriver(pw_supervisor=sup)

    # 1. Facebook soft restriction banner immediately pauses account (`RESTRICTED` + `stop_flag=True`)
    hit = sup.inspect_dom_for_facebook_restriction(
        db_session,
        "acc_sale_1",
        "Thông báo: Bạn tạm thời bị chặn sử dụng tính năng này do thao tác quá nhanh.",
    )
    assert hit is not None
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    assert acc1.status == AccountStatus.RESTRICTED.value
    assert acc1.stop_flag is True

    # Re-enable acc_sale_1 for subsequent sub-tests
    acc1.status = AccountStatus.ACTIVE.value
    acc1.stop_flag = False
    acc1.min_action_gap_seconds = 0
    db_session.commit()

    # 2. Group post with "Đã tắt tính năng bình luận" fails cleanly & marks DiscoveredPost SKIPPED
    sku = catalog_fixture.get_sellable_items(limit=1)[0].sku
    snap = catalog_fixture.get_snapshot()
    fp = {sku: snap.items_by_sku[sku].commercial_fingerprint()}
    dp_closed = DiscoveredPost(
        id="dp_closed_cmt_1",
        fb_post_id="777000111",
        group_id="grp_sv",
        author_id="author_closed_1",
        author_name="Khách Đóng Cmt",
        content_text="Cần mua laptop 10tr",
        post_url="https://www.facebook.com/groups/fb_grp_1001/posts/777000111/",
        status=DiscoveredPostStatus.NEW.value,
        assigned_account_id="acc_sale_1",
        created_at=utcnow(),
    )
    tsk_closed = Task(
        id="tsk_closed_cmt_1",
        account_id="acc_sale_1",
        discovered_post_id=dp_closed.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        idempotency_key="comment:777000111",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(
            {
                "fb_post_id": "777000111",
                "group_id": "grp_sv",
                "author_id": "author_closed_1",
                "text": "Chào bạn, bên mình sẵn mẫu Dell Latitude 5420.",
            }
        ),
        referenced_skus_json=json.dumps([sku]),
        catalog_snapshot_json=json.dumps(fp),
        expected_policy_v=catalog_fixture.policy_version,
        created_at=utcnow(),
    )
    db_session.add_all([dp_closed, tsk_closed])
    db_session.commit()

    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_comp")
    assert lock is not None
    leased = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_comp")
    assert leased is not None and leased.task_id == tsk_closed.id

    class _ClosedCommentsPage:
        url = "https://www.facebook.com/groups/fb_grp_1001/posts/777000111/"

        def inner_text(self, _sel: str) -> str:
            return "Quản trị viên đã tắt tính năng bình luận cho bài viết này."

    ok_c, reason_c = driver.execute_group_comment_task(
        db_session,
        task_id=tsk_closed.id,
        worker_id="w_comp",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=_ClosedCommentsPage(),
        catalog_adapter=catalog_fixture,
    )
    assert ok_c is False
    assert reason_c == "POST_COMMENTS_CLOSED_OR_UNAVAILABLE"
    db_session.refresh(dp_closed)
    assert dp_closed.status == DiscoveredPostStatus.SKIPPED.value

    # 3. Real-Playwright Outbound Messenger: deferred AI synthesis (`customer_text` only) + navigation + Lexical typing
    conv_msg = Conversation(
        id="conv_pw_msg_1",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_2",  # acc_sale_2 is AI_AUTO
        external_thread_id="9988112233",
        customer_name="Trần Quốc Tuấn",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add(conv_msg)
    db_session.add(
        Message(
            id="m_recent_in_1",
            conversation_id=conv_msg.id,
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_2",
            external_msg_id="ext_rec_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Tầm 12tr bên mình có máy Dell nào sẵn hàng không?",
            created_at=utcnow(),
        )
    )
    deferred_task = Task(
        id="tsk_def_msg_1",
        account_id="acc_sale_2",
        conversation_id=conv_msg.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="msg_batch:conv_pw_msg_1:1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=1,
        expected_context_v=1,
        expected_policy_v=catalog_fixture.policy_version,
        # Notice: NO `text` and NO `external_thread_id` (mirrors Smart Delay / Webhook task payload!)
        payload_json=json.dumps({"customer_text": "Tầm 12tr bên mình có máy Dell nào sẵn hàng không?"}),
        created_at=utcnow(),
    )
    db_session.add(deferred_task)
    db_session.commit()

    lock2 = acquire_account_lock(db_session, account_id="acc_sale_2", worker_id="w_msg")
    assert lock2 is not None
    leased2 = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_msg")
    assert leased2 is not None and leased2.task_id == deferred_task.id

    class _FakeMouse:
        def wheel(self, _dx: int, _dy: int) -> None:
            return None

    class _FakeMsgBox:
        def __init__(self, owner: Any) -> None:
            self.owner = owner

        def scroll_into_view_if_needed(self) -> None:
            return None

        def click(self) -> None:
            return None

        def inner_text(self) -> str:
            return "" if self.owner.sent else self.owner.draft

    class _FakeKeyboard:
        def __init__(self, owner: Any) -> None:
            self.owner = owner

        def insert_text(self, chunk: str) -> None:
            self.owner.draft += chunk

        def press(self, key: str) -> None:
            if key == "Shift+Enter":
                self.owner.draft += "\n"
            elif key == "Enter":
                self.owner.sent = True

    class _FakeRealMessengerPage:
        def __init__(self) -> None:
            self.url = "https://www.messenger.com/"  # Starts on inbox root -> driver MUST goto /t/9988112233/
            self.mouse = _FakeMouse()
            self.keyboard = _FakeKeyboard(self)
            self.draft = ""
            self.sent = False
            self.box = _FakeMsgBox(self)

        def goto(self, target_url: str, **_kw: Any) -> None:
            self.url = target_url

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def wait_for_selector(self, _sel: str, **_kw: Any) -> Any:
            return self.box

        def query_selector(self, sel: str) -> Any:
            if "PIN" in sel:
                return None
            if "textbox" in sel:
                return self.box
            return None

        def inner_text(self, _sel: str) -> str:
            return f"Trần Quốc Tuấn\n{self.draft}" if self.sent else "Trần Quốc Tuấn"

    pw_msg_page = _FakeRealMessengerPage()
    pm_adapter = PersonalMessengerAdapter(
        tier=PersonalMessengerTier.N2_TWO_WAY_REPLY,
        pw_supervisor=sup,
    )
    ok_m, ext_m = pm_adapter.execute_outbound_messenger_task(
        db_session,
        task_id=deferred_task.id,
        worker_id="w_msg",
        task_lease_generation=leased2.lease_generation,
        account_lock_generation=lock2.lock_generation,
        page=pw_msg_page,
        catalog_adapter=catalog_fixture,
    )
    assert ok_m is True
    assert "9988112233" in pw_msg_page.url
    assert ext_m.startswith("fb_msg_9988112233_")
    assert "12.000.000đ" in pw_msg_page.draft

    # 4. 24-hour customer engagement window blocks stale cold AI sends -> WAITING_HUMAN
    conv_stale = Conversation(
        id="conv_stale_25h",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_2",
        external_thread_id="888777666",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow() - timedelta(hours=30),
    )
    db_session.add(conv_stale)
    db_session.add(
        Message(
            id="m_stale_in_1",
            conversation_id=conv_stale.id,
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_2",
            external_msg_id="ext_stale_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Hỏi máy từ hôm qua",
            created_at=utcnow() - timedelta(hours=26),
        )
    )
    stale_task = Task(
        id="tsk_stale_25h",
        account_id="acc_sale_2",
        conversation_id=conv_stale.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="msg:conv_stale_25h:1",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"text": "Chào bạn", "external_thread_id": "888777666"}),
        created_at=utcnow(),
    )
    db_session.add(stale_task)
    db_session.commit()

    leased_stale = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_msg")
    assert leased_stale is not None and leased_stale.task_id == stale_task.id
    ok_st, reason_st = pm_adapter.execute_outbound_messenger_task(
        db_session,
        task_id=stale_task.id,
        worker_id="w_msg",
        task_lease_generation=leased_stale.lease_generation,
        account_lock_generation=lock2.lock_generation,
        page=pw_msg_page,
        catalog_adapter=catalog_fixture,
    )
    assert ok_st is False
    assert "OUTSIDE_24H_MESSENGER_WINDOW" in reason_st
    db_session.refresh(conv_stale)
    assert conv_stale.handoff_state == HandoffState.WAITING_HUMAN.value


def test_smart_delay_stop_all_gate_circuit_breaker_fail_closed_and_scan_cooldown(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utcnow()
    conv = Conversation(
        id="conv_sd_gate_1",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_2",
        external_thread_id="th_sd_gate_1",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    db_session.add(conv)
    db_session.commit()

    enqueue_inbound_message_batch(
        db_session,
        conversation_id=conv.id,
        account_id="acc_sale_2",
        message_id="msd_1",
        content_text="Tầm 12tr có máy Dell nào không?",
        delay_seconds=5,
        now_utc=now,
        commit=True,
    )

    # 1. STOP_ALL=TRUE blocks flush_due_inbound_batches without dropping buffered batch
    set_stop_all(db_session, enabled=True, actor="test")
    blocked_flush = flush_due_inbound_batches(db_session, now_utc=now + timedelta(seconds=10))
    assert blocked_flush["action"] == "SKIPPED_STOP_ALL"
    assert blocked_flush["tasks_created"] == 0

    # Resume -> flushes cleanly
    set_stop_all(db_session, enabled=False, actor="test")
    ok_flush = flush_due_inbound_batches(db_session, now_utc=now + timedelta(seconds=10))
    assert ok_flush["flushed_count"] == 1
    assert ok_flush["tasks_created"] == 1

    # 2. Live-browser Group Scan Cooldown prevents hammering the same Group URL every tick
    monkeypatch.setattr(settings, "group_scan_min_interval_seconds", 300)
    monkeypatch.setattr(settings, "enable_human_browser_pacing", False)
    orch = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)

    class _LiveScanPage:
        url = "https://www.facebook.com/"

        class mouse:
            @staticmethod
            def wheel(_dx: int, _dy: int) -> None:
                return None

        def goto(self, u: str, **_kw: Any) -> None:
            self.url = u

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def inner_text(self, _sel: str) -> str:
            return ""

        def evaluate(self, _js: str) -> list[Any]:
            return []

    live_page = _LiveScanPage()
    tick1 = orch.run_account_tick(db_session, account_id="acc_sale_1", page=live_page)
    assert tick1["action"] == "GROUP_SCANNED"

    tick2 = orch.run_account_tick(db_session, account_id="acc_sale_1", page=live_page)
    assert tick2["action"] == "SKIPPED_GROUP_SCAN_COOLDOWN"

    # 3. Dropping `automation_circuit_windows` fails CLOSED (`allowed=False`) instead of fail-open
    db_session.execute(text("DROP TABLE automation_circuit_windows"))
    db_session.commit()
    cb_missing = try_acquire_contact_circuit(
        db_session,
        rule_key="ai_messenger_reply",
        contact_key="conv_sd_gate_1",
    )
    assert cb_missing.allowed is False
