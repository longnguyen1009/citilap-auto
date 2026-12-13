"""
IMP-03 Regression Suite (Offline SQLite + FakeTransport):
- Final dispatch enforces per-account hourly/daily comment caps, daily post cap, and min action gap
  even when many tasks were enqueued before hitting any ceiling.
- SENDING, UNCERTAIN, and SUCCEEDED tasks all consume quota and min-gap windows (never ignored).
- HUMAN Messenger replies remain strictly exempt from comment/post quotas and min-action-gap pacing.
- Atomic cross-group / cross-account AuthorLead reservation happens at authorize_dispatch (never at
  enqueue, SHADOW, or OFF), retains reservation on UNCERTAIN and conservatively on FAILED.
- Missing/unstable author_id never auto-dispatches GROUP_COMMENT (logged as SHADOW_LOGGED for review
  at pipeline and rejected as MISSING_STABLE_AUTHOR_ID at final gate).
- Lease / AccountLock TTL is re-checked with fresh timestamps after pre_send_catalog_validator I/O
  and immediately before conditional LEASED -> SENDING transition.

Note: Real multi-connection PostgreSQL concurrency remains Needs-validation until IMP-07.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

import app.core.engine as engine_mod
from app.catalog.adapter import CatalogAdapter
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    lease_next_task,
    mark_crashed_sending_tasks_uncertain,
)
from app.core.models import (
    Account,
    AuthorLead,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.sync import InboxType, handle_chatwoot_message_webhook
from app.transport import FacebookGroupPipeline, FakeTransport, MetaPagesPublisher


def test_imp03_prequeued_comments_and_posts_enforce_caps_and_preserve_human_messenger_priority(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    transport = FakeTransport()

    acc1 = db_session.get(Account, "acc_sale_1")
    acc2 = db_session.get(Account, "acc_sale_2")
    assert acc1 is not None and acc2 is not None

    # Verify default production F1 quotas remain intact (3/hr, 8/day, 2 posts/day, 180s gap)
    assert acc1.max_comments_per_hour == 3
    assert acc1.max_comments_per_day == 8
    assert acc1.max_posts_per_day == 2
    assert acc1.min_action_gap_seconds == 180

    # --- Scenario A: 5 comments enqueued BEFORE dispatching any -> hourly cap 3/hr enforced at final gate ---
    acc1.min_action_gap_seconds = 0
    db_session.commit()

    queued_tasks: list[Task] = []
    for idx in range(5):
        _post, task = pipeline.process_scanned_post(
            db_session,
            group_id="grp_sv",
            account_id="acc_sale_1",
            fb_post_id=f"P_HR_{idx}",
            author_id=f"auth_hr_{idx}",
            author_name=f"Khách HR {idx}",
            content_text="Cần tìm laptop tầm 10tr học kế toán",
        )
        assert task is not None
        queued_tasks.append(task)

    # Enqueue must NEVER pre-reserve AuthorLead
    assert db_session.query(AuthorLead).count() == 0

    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_quota_1")
    assert lock1 is not None

    results: list[tuple[bool, str]] = []
    for _ in range(5):
        leased = lease_next_task(
            db_session,
            account_id="acc_sale_1",
            worker_id="w_quota_1",
            allowed_types=[TaskType.GROUP_COMMENT.value],
        )
        assert leased is not None
        res = transport.execute_leased_task(
            db_session,
            task_id=leased.task_id,
            worker_id="w_quota_1",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock1.lock_generation,
            catalog_adapter=catalog_fixture,
        )
        results.append(res)

    assert [r[0] for r in results] == [True, True, True, False, False]
    assert "HOURLY_COMMENT_LIMIT_REACHED" in results[3][1]
    assert "HOURLY_COMMENT_LIMIT_REACHED" in results[4][1]
    assert len(transport.sent_records) == 3
    # Blocked tasks must NOT reserve their authors
    assert db_session.get(AuthorLead, "auth_hr_3") is None
    assert db_session.get(AuthorLead, "auth_hr_4") is None

    # --- Scenario B: HUMAN Messenger reply MUST NOT be delayed/blocked by comment quota or min_gap ---
    acc1.min_action_gap_seconds = 180
    db_session.commit()
    human_ev = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_1",
        external_thread_id="th_human_prio",
        external_msg_id="m_human_prio_1",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Dạ em gửi ảnh thật máy Dell 5420 ngay ạ!",
    )
    assert human_ev.created_task_id is not None
    leased_human = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_quota_1",
        allowed_types=[TaskType.MESSENGER_SEND.value],
    )
    assert leased_human is not None and leased_human.task_id == human_ev.created_task_id
    ok_human, _ = transport.execute_leased_task(
        db_session,
        task_id=leased_human.task_id,
        worker_id="w_quota_1",
        task_lease_generation=leased_human.lease_generation,
        account_lock_generation=lock1.lock_generation,
    )
    assert ok_human is True

    # --- Scenario C: Daily comment cap enforced across pre-queued tasks (no midnight-UTC flakiness) ---
    db_session.add(
        FacebookGroup(
            id="grp_daily",
            fb_group_id="fb_grp_daily_1",
            name="Group Daily Cap",
            allow_comment=True,
            allow_post=True,
            assigned_account_id="acc_sale_2",
        )
    )
    acc2.max_comments_per_hour = 10
    acc2.max_comments_per_day = 4
    acc2.max_posts_per_day = 2
    acc2.min_action_gap_seconds = 0
    db_session.commit()

    for idx in range(5):
        _p, t_day = pipeline.process_scanned_post(
            db_session,
            group_id="grp_daily",
            account_id="acc_sale_2",
            fb_post_id=f"P_DAY_{idx}",
            author_id=f"auth_day_{idx}",
            author_name=f"Khách Day {idx}",
            content_text="Cần tìm laptop tầm 10tr học kế toán",
        )
        assert t_day is not None

    lock2 = acquire_account_lock(db_session, account_id="acc_sale_2", worker_id="w_quota_2")
    assert lock2 is not None

    daily_outcomes: list[tuple[bool, str]] = []
    for _ in range(5):
        leased_d = lease_next_task(
            db_session,
            account_id="acc_sale_2",
            worker_id="w_quota_2",
            allowed_types=[TaskType.GROUP_COMMENT.value],
        )
        assert leased_d is not None
        daily_outcomes.append(
            transport.execute_leased_task(
                db_session,
                task_id=leased_d.task_id,
                worker_id="w_quota_2",
                task_lease_generation=leased_d.lease_generation,
                account_lock_generation=lock2.lock_generation,
                catalog_adapter=catalog_fixture,
            )
        )
    assert [r[0] for r in daily_outcomes] == [True, True, True, True, False]
    assert "DAILY_COMMENT_LIMIT_REACHED" in daily_outcomes[4][1]

    # --- Scenario D: Daily post cap (2/day) enforced across pre-queued GROUP_POST tasks ---
    publisher = MetaPagesPublisher(page_id="page_test", access_token="token_test")
    for _ in range(3):
        publisher.create_publish_plan(
            db_session,
            account_id="acc_sale_2",
            target_type="GROUP",
            target_id="grp_daily",
            skus=["CL-DL-5420-01"],
            catalog_adapter=catalog_fixture,
        )

    post_outcomes: list[tuple[bool, str]] = []
    for _ in range(3):
        leased_p = lease_next_task(
            db_session,
            account_id="acc_sale_2",
            worker_id="w_quota_2",
            allowed_types=[TaskType.GROUP_POST.value],
        )
        assert leased_p is not None
        post_outcomes.append(
            transport.execute_leased_task(
                db_session,
                task_id=leased_p.task_id,
                worker_id="w_quota_2",
                task_lease_generation=leased_p.lease_generation,
                account_lock_generation=lock2.lock_generation,
                catalog_adapter=catalog_fixture,
            )
        )
    assert [r[0] for r in post_outcomes] == [True, True, False]
    assert "DAILY_POST_LIMIT_REACHED" in post_outcomes[2][1]


def test_imp03_min_action_gap_blocks_immediate_second_comment_and_allows_after_gap(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    transport = FakeTransport()

    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None and acc1.min_action_gap_seconds == 180

    _p1, t1 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_GAP_1",
        author_id="auth_gap_1",
        author_name="Khách Gap 1",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    _p2, t2 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_GAP_2",
        author_id="auth_gap_2",
        author_name="Khách Gap 2",
        content_text="Cần tìm laptop tầm 12tr văn phòng",
    )
    assert t1 is not None and t2 is not None

    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_gap")
    assert lock1 is not None

    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_gap")
    assert lease1 is not None and lease1.task_id == t1.id
    ok1, _ = transport.execute_leased_task(
        db_session,
        task_id=t1.id,
        worker_id="w_gap",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock1.lock_generation,
        catalog_adapter=catalog_fixture,
    )
    assert ok1 is True
    assert db_session.get(AuthorLead, "auth_gap_1") is not None

    # Immediate second comment must be blocked by 180s min gap without reserving auth_gap_2
    lease2 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_gap")
    assert lease2 is not None and lease2.task_id == t2.id
    ok2_early, reason2_early = authorize_dispatch(
        db_session,
        task_id=t2.id,
        worker_id="w_gap",
        task_lease_generation=lease2.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok2_early is False
    assert "MIN_GAP_NOT_MET" in reason2_early
    db_session.refresh(t2)
    assert t2.status == TaskStatus.LEASED.value
    assert db_session.get(AuthorLead, "auth_gap_2") is None

    # Once > 180s have elapsed since Task 1, Task 2 is authorized cleanly
    past_ts = utcnow() - timedelta(seconds=185)
    t1_db = db_session.get(Task, t1.id)
    assert t1_db is not None
    t1_db.sending_started_at = past_ts
    t1_db.completed_at = past_ts
    acc1.last_action_at = past_ts
    db_session.commit()

    ok2_after, reason2_after = authorize_dispatch(
        db_session,
        task_id=t2.id,
        worker_id="w_gap",
        task_lease_generation=lease2.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok2_after is True and reason2_after == "AUTHORIZED_SENDING"
    assert db_session.get(AuthorLead, "auth_gap_2") is not None


def test_imp03_two_accounts_same_author_atomic_final_gate_reservation(
    db_session: Session, catalog_fixture: CatalogAdapter, monkeypatch
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)

    db_session.add(
        FacebookGroup(
            id="grp_cross_2",
            fb_group_id="fb_grp_cross_2",
            name="Chợ Laptop Thứ 2",
            allow_comment=True,
            allow_post=True,
            assigned_account_id="acc_sale_2",
        )
    )
    db_session.commit()

    # Simulate the legacy queue created before HuntCase existed. The final gate must still work.
    monkeypatch.setattr("app.hunting.cases.claim", lambda db, pid, author, details: pid)
    # Both accounts enqueue tasks for the SAME author across 2 different Groups before either dispatches
    _p1, t1 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_CROSS_A",
        author_id="author_shared_99",
        author_name="Khách Post 2 Group",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    _p2, t2 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_cross_2",
        account_id="acc_sale_2",
        fb_post_id="P_CROSS_B",
        author_id="author_shared_99",
        author_name="Khách Post 2 Group",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert t1 is not None and t2 is not None
    assert db_session.get(AuthorLead, "author_shared_99") is None

    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_acc1")
    lock2 = acquire_account_lock(db_session, account_id="acc_sale_2", worker_id="w_acc2")
    assert lock1 is not None and lock2 is not None
    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_acc1")
    lease2 = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_acc2")
    assert lease1 is not None and lease2 is not None

    # Account 1 wins atomic author reservation at final gate (stays SENDING)
    ok1, reason1 = authorize_dispatch(
        db_session,
        task_id=t1.id,
        worker_id="w_acc1",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok1 is True and reason1 == "AUTHORIZED_SENDING"

    # Account 2 hits final gate even while Account 1 is still SENDING -> blocked & cancelled
    ok2, reason2 = authorize_dispatch(
        db_session,
        task_id=t2.id,
        worker_id="w_acc2",
        task_lease_generation=lease2.lease_generation,
        account_lock_generation=lock2.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok2 is False
    assert "AUTHOR_RECENTLY_CONTACTED_BY_acc_sale_1" in reason2
    db_session.refresh(t1)
    db_session.refresh(t2)
    assert t1.status == TaskStatus.SENDING.value
    assert t2.status == TaskStatus.CANCELLED_STALE.value


def test_imp03_uncertain_and_sending_consume_quota_and_author_reservation_plus_conservative_failed(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    transport = FakeTransport()

    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.max_comments_per_hour = 2
    acc1.min_action_gap_seconds = 0
    db_session.add(
        FacebookGroup(
            id="grp_unc_2",
            fb_group_id="fb_grp_unc_2",
            name="Group Uncertain 2",
            allow_comment=True,
            allow_post=True,
            assigned_account_id="acc_sale_2",
        )
    )
    db_session.commit()

    _p1, t1 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_UNC_1",
        author_id="auth_unc_1",
        author_name="Khách UNC 1",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    _p2, t2 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_UNC_2",
        author_id="auth_unc_2",
        author_name="Khách UNC 2",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    _p3, t3 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_UNC_3",
        author_id="auth_unc_3",
        author_name="Khách UNC 3",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert t1 is not None and t2 is not None and t3 is not None

    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_unc1")
    assert lock1 is not None

    # Task 1 enters SENDING and crashes -> recovery marks it UNCERTAIN (0 blind retry)
    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_unc1")
    assert lease1 is not None and lease1.task_id == t1.id
    transport.set_failure_mode(t1.id, "crash_during_send")
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_DURING_SENDING"):
        transport.execute_leased_task(
            db_session,
            task_id=t1.id,
            worker_id="w_unc1",
            task_lease_generation=lease1.lease_generation,
            account_lock_generation=lock1.lock_generation,
            catalog_adapter=catalog_fixture,
        )
    assert mark_crashed_sending_tasks_uncertain(db_session) == 1
    db_session.refresh(t1)
    assert t1.status == TaskStatus.UNCERTAIN.value

    # Task 2 enters SENDING and remains in-flight
    lease2 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_unc1")
    assert lease2 is not None and lease2.task_id == t2.id
    ok2, _ = authorize_dispatch(
        db_session,
        task_id=t2.id,
        worker_id="w_unc1",
        task_lease_generation=lease2.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok2 is True

    # Task 3 MUST be blocked because 1 UNCERTAIN + 1 SENDING == 2/hr ceiling
    lease3 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_unc1")
    assert lease3 is not None and lease3.task_id == t3.id
    ok3, reason3 = authorize_dispatch(
        db_session,
        task_id=t3.id,
        worker_id="w_unc1",
        task_lease_generation=lease3.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok3 is False
    assert "HOURLY_COMMENT_LIMIT_REACHED:2" in reason3

    # Another account cannot comment on UNCERTAIN Task 1's author (reservation stays held)
    snap_dup = catalog_fixture.get_snapshot()
    fp_dup = snap_dup.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()
    dp_dup = DiscoveredPost(
        id="dp_unc_dup",
        fb_post_id="P_UNC_1_OTHER_GRP",
        group_id="grp_unc_2",
        author_id="auth_unc_1",
        author_name="Khách UNC 1",
        content_text="Cần tìm laptop tầm 10tr",
        assigned_account_id="acc_sale_2",
    )
    t_dup = Task(
        id="tsk_unc_dup",
        account_id="acc_sale_2",
        discovered_post_id=dp_dup.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:P_UNC_1_OTHER_GRP",
        status=TaskStatus.PENDING.value,
        payload_json='{"group_id":"grp_unc_2","fb_post_id":"P_UNC_1_OTHER_GRP","author_id":"auth_unc_1","text":"hi"}',
        referenced_skus_json=json.dumps(["CL-DL-5420-01"]),
        catalog_snapshot_json=json.dumps({"CL-DL-5420-01": fp_dup}),
        expected_policy_v=catalog_fixture.policy_version,
    )
    db_session.add_all([dp_dup, t_dup])
    db_session.commit()

    lock2 = acquire_account_lock(db_session, account_id="acc_sale_2", worker_id="w_unc2")
    assert lock2 is not None
    lease_dup = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_unc2")
    assert lease_dup is not None and lease_dup.task_id == t_dup.id
    ok_dup, reason_dup = authorize_dispatch(
        db_session,
        task_id=t_dup.id,
        worker_id="w_unc2",
        task_lease_generation=lease_dup.lease_generation,
        account_lock_generation=lock2.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok_dup is False
    assert "AUTHOR_RECENTLY_CONTACTED_BY_acc_sale_1" in reason_dup

    # Conservative FAILED policy: reservation acquired at SENDING is retained on FAILED
    _pf, tf = pipeline.process_scanned_post(
        db_session,
        group_id="grp_unc_2",
        account_id="acc_sale_2",
        fb_post_id="P_FAIL_1",
        author_id="auth_fail_1",
        author_name="Khách Fail",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert tf is not None
    lease_f = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_unc2")
    assert lease_f is not None and lease_f.task_id == tf.id
    ok_f, _ = authorize_dispatch(
        db_session,
        task_id=tf.id,
        worker_id="w_unc2",
        task_lease_generation=lease_f.lease_generation,
        account_lock_generation=lock2.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok_f is True
    complete_task_dispatch(
        db_session,
        task_id=tf.id,
        outcome=TaskStatus.FAILED,
        worker_id="w_unc2",
        task_lease_generation=lease_f.lease_generation,
        account_lock_generation=lock2.lock_generation,
        error_message="platform error",
    )
    lead_fail = db_session.get(AuthorLead, "auth_fail_1")
    assert lead_fail is not None and lead_fail.last_commented_at is not None


def test_imp03_shadow_and_off_modes_never_occupy_author_contact(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None

    # SHADOW mode logs post for review without creating Task or reserving AuthorLead
    acc1.group_mode = GroupMode.SHADOW.value
    db_session.commit()
    p_shadow, t_shadow = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_SHAD_1",
        author_id="auth_shadow_only",
        author_name="Khách Shadow",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert p_shadow.status == DiscoveredPostStatus.SHADOW_LOGGED.value
    assert t_shadow is None
    assert db_session.get(AuthorLead, "auth_shadow_only") is None

    # OFF mode skips without creating Task or reserving AuthorLead
    acc1.group_mode = GroupMode.OFF.value
    db_session.commit()
    p_off, t_off = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_OFF_1",
        author_id="auth_off_only",
        author_name="Khách Off",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert p_off.status == DiscoveredPostStatus.SKIPPED.value
    assert t_off is None
    assert db_session.get(AuthorLead, "auth_off_only") is None

    # Switching to AI_AUTO later can still contact auth_shadow_only on a new post
    acc1.group_mode = GroupMode.AI_AUTO.value
    db_session.commit()
    _p_live, t_live = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_SHAD_LATER_2",
        author_id="auth_shadow_only",
        author_name="Khách Shadow",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert t_live is not None
    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_shad")
    assert lock1 is not None
    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_shad")
    assert lease1 is not None and lease1.task_id == t_live.id
    ok_live, reason_live = authorize_dispatch(
        db_session,
        task_id=t_live.id,
        worker_id="w_shad",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok_live is True and reason_live == "AUTHORIZED_SENDING"


def test_imp03_missing_stable_author_id_never_auto_dispatches(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)

    # 1. Pipeline in AI_AUTO saves missing/unstable author_id as SHADOW_LOGGED for manual review (0 tasks)
    for idx, bad_author in enumerate((None, "   ", "temp_anon_1", "unknown")):
        post, task = pipeline.process_scanned_post(
            db_session,
            group_id="grp_sv",
            account_id="acc_sale_1",
            fb_post_id=f"P_NO_AUTH_{idx}",
            author_id=bad_author,
            author_name="Người Ẩn Danh",
            content_text="Cần tìm laptop tầm 10tr học kế toán",
        )
        assert post.status == DiscoveredPostStatus.SHADOW_LOGGED.value
        assert post.rendered_comment_text is not None
        assert task is None

    assert db_session.query(AuthorLead).count() == 0

    # 2. Even if a GROUP_COMMENT task is inserted directly without a stable author_id, final gate blocks it
    dp_no_auth = DiscoveredPost(
        id="dp_direct_no_auth",
        fb_post_id="P_DIRECT_NO_AUTH",
        group_id="grp_sv",
        author_id=None,
        author_name="Ẩn danh",
        content_text="Cần tìm laptop 10tr",
        assigned_account_id="acc_sale_1",
    )
    t_direct = Task(
        id="tsk_direct_no_auth",
        account_id="acc_sale_1",
        discovered_post_id=dp_no_auth.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:P_DIRECT_NO_AUTH",
        status=TaskStatus.PENDING.value,
        payload_json='{"group_id":"grp_sv","fb_post_id":"P_DIRECT_NO_AUTH","text":"hello"}',
    )
    db_session.add_all([dp_no_auth, t_direct])
    db_session.commit()

    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_noauth")
    assert lock1 is not None
    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_noauth")
    assert lease1 is not None and lease1.task_id == t_direct.id

    ok, reason = authorize_dispatch(
        db_session,
        task_id=t_direct.id,
        worker_id="w_noauth",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock1.lock_generation,
    )
    assert ok is False
    assert reason == "MISSING_STABLE_AUTHOR_ID"
    db_session.refresh(t_direct)
    assert t_direct.status == TaskStatus.CANCELLED_STALE.value
    assert db_session.query(AuthorLead).count() == 0


def test_imp03_lease_or_lock_expiry_during_catalog_validator_blocks_dispatch(
    db_session: Session, catalog_fixture: CatalogAdapter, monkeypatch: pytest.MonkeyPatch
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    bind = db_session.get_bind()

    t0 = utcnow()
    clock = {"now": t0}
    monkeypatch.setattr(engine_mod, "utcnow", lambda: clock["now"])

    # --- Subcase A: Clock advances past Task.lease_until DURING slow catalog validator ---
    # Neither lease_until nor lock_until is mutated; this proves authorize_dispatch does NOT
    # reuse a stale pre-I/O timestamp to pass the conditional transition after lease expiry.
    _p1, t1 = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_VAL_EXP_1",
        author_id="auth_val_exp_1",
        author_name="Khách Val 1",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert t1 is not None
    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_val", ttl_seconds=60)
    assert lock1 is not None
    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_val", lease_seconds=20)
    assert lease1 is not None and lease1.task_id == t1.id

    def _slow_validator_advances_past_task_lease(_task: Task) -> tuple[bool, str | None]:
        clock["now"] = t0 + timedelta(seconds=25)  # Task lease (20s) expired; AccountLock (60s) still valid
        return True, None

    ok_a, reason_a = authorize_dispatch(
        db_session,
        task_id=t1.id,
        worker_id="w_val",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=_slow_validator_advances_past_task_lease,
    )
    assert ok_a is False
    assert reason_a == "TASK_LEASE_INVALID_OR_EXPIRED"
    with Session(bind) as verifier:
        fresh_t1 = verifier.get(Task, t1.id)
        assert fresh_t1 is not None and fresh_t1.status == TaskStatus.LEASED.value
        assert verifier.get(AuthorLead, "auth_val_exp_1") is None

    # --- Subcase B: Clock advances past AccountLock.lock_until DURING slow validator ---
    clock["now"] = t0
    lock2 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_val", ttl_seconds=10)
    assert lock2 is not None
    t1_row = db_session.get(Task, t1.id)
    assert t1_row is not None
    t1_row.lease_until = t0 + timedelta(seconds=60)
    db_session.commit()

    def _slow_validator_advances_past_account_lock(_task: Task) -> tuple[bool, str | None]:
        clock["now"] = t0 + timedelta(seconds=15)  # AccountLock (10s) expired; Task lease (60s) still valid
        return True, None

    ok_b, reason_b = authorize_dispatch(
        db_session,
        task_id=t1.id,
        worker_id="w_val",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock2.lock_generation,
        pre_send_catalog_validator=_slow_validator_advances_past_account_lock,
    )
    assert ok_b is False
    assert reason_b == "ACCOUNT_LOCK_INVALID_OR_EXPIRED"
    with Session(bind) as verifier:
        fresh_t1_b = verifier.get(Task, t1.id)
        assert fresh_t1_b is not None and fresh_t1_b.status == TaskStatus.LEASED.value
        assert verifier.get(AuthorLead, "auth_val_exp_1") is None

    # --- Subcase C: Lease expires during validator AND validator returns False -> must NOT mutate to BLOCKED ---
    clock["now"] = t0
    lock3 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_val", ttl_seconds=60)
    assert lock3 is not None
    t1_row2 = db_session.get(Task, t1.id)
    assert t1_row2 is not None
    t1_row2.lease_until = t0 + timedelta(seconds=10)
    db_session.commit()

    def _slow_validator_expires_and_fails(_task: Task) -> tuple[bool, str | None]:
        clock["now"] = t0 + timedelta(seconds=20)
        return False, "PRICE_CHANGED"

    ok_c, reason_c = authorize_dispatch(
        db_session,
        task_id=t1.id,
        worker_id="w_val",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock3.lock_generation,
        pre_send_catalog_validator=_slow_validator_expires_and_fails,
    )
    assert ok_c is False
    assert reason_c == "TASK_LEASE_INVALID_OR_EXPIRED"
    with Session(bind) as verifier:
        fresh_t1_c = verifier.get(Task, t1.id)
        assert fresh_t1_c is not None and fresh_t1_c.status == TaskStatus.LEASED.value
