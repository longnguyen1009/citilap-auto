"""
IMP-11 Regression Suite — Fail-Closed Catalog Pre-Send Validation (05-data-and-contracts.md §1.1 & §2.3):
- Malformed / wrong-typed / empty referenced_skus_json and catalog_snapshot_json fail closed.
- Missing SKU fingerprint or missing fingerprint fields fail closed.
- Changes in `model_name` or `battery_test` block dispatch (`BLOCKED_CATALOG_CHANGED`).
- Refresh failure marks commercial validation stale even when cache age < 30 min, keeps snapshot for UI,
  returns blocked reason instead of raising, never falls back to sample catalog, and only clears after a
  subsequent successful refresh.
- `authorize_dispatch` enforces `pre_send_catalog_validator` for AI GROUP_COMMENT/GROUP_POST/PAGE_POST
  and AI tasks carrying catalog metadata (no payload bypass, no AuthorLead reservation when blocked),
  fails closed on validator exception while preserving lease/lock re-check before mutation, and performs
  zero CSV/HTTP I/O inside DB locks when using the built-in validator.
- HUMAN non-commercial Messenger replies remain exempt and keep priority without catalog snapshots.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

import app.core.engine as engine_mod
from app.catalog.adapter import CatalogAdapter
from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task
from app.core.kpi import MessengerAIConsultant
from app.core.models import (
    Account,
    AuthorLead,
    Conversation,
    DiscoveredPost,
    HandoffState,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.sync import InboxType, handle_chatwoot_message_webhook
from app.transport import FacebookGroupPipeline, FakeTransport, MetaPagesPublisher

_SAMPLE_ROWS: list[dict[str, Any]] = [
    {
        "sku": "CL-DL-5420-01",
        "model_name": "Dell Latitude 5420",
        "specs_summary": "i5-1135G7 / RAM 16GB / SSD 256GB",
        "price_vnd": "10500000",
        "status": "CON_HANG",
        "image_urls": "https://images.citilap.vn/dl-5420-1.jpg",
        "warranty_note": "BH 6 tháng",
        "battery_test": None,
        "source_updated_at": "2026-11-21T08:00:00+07:00",
    },
    {
        "sku": "CL-DL-7420-02",
        "model_name": "Dell Latitude 7420 Carbon",
        "specs_summary": "i7-1185G7 / RAM 16GB / SSD 512GB",
        "price_vnd": "12000000",
        "status": "CON_HANG",
        "image_urls": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view?usp=sharing",
        "warranty_note": "BH 6 tháng",
        "battery_test": "Pin thực tế ~5h văn phòng",
        "source_updated_at": "2026-11-21T08:00:00+07:00",
    },
]


def _make_group_comment_task(
    session: Session,
    *,
    task_id: str,
    author_id: str,
    referenced_skus_json: str,
    catalog_snapshot_json: str | None,
    expected_policy_v: str | None = "policy_v1.0",
    payload_extra: dict[str, Any] | None = None,
) -> Task:
    dp = DiscoveredPost(
        id=f"dp_{task_id}",
        fb_post_id=f"fb_{task_id}",
        group_id="grp_sv",
        author_id=author_id,
        author_name="Khách IMP11",
        content_text="Cần tìm laptop tầm 10tr",
        assigned_account_id="acc_sale_1",
    )
    payload: dict[str, Any] = {
        "group_id": "grp_sv",
        "fb_post_id": f"fb_{task_id}",
        "author_id": author_id,
        "text": "Tư vấn laptop",
    }
    if payload_extra:
        payload.update(payload_extra)
    task = Task(
        id=task_id,
        account_id="acc_sale_1",
        discovered_post_id=dp.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key=f"comment:fb_{task_id}",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(payload, ensure_ascii=False),
        referenced_skus_json=referenced_skus_json,
        catalog_snapshot_json=catalog_snapshot_json,
        expected_policy_v=expected_policy_v,
    )
    session.add_all([dp, task])
    session.commit()
    return task


def test_imp11_malformed_wrong_type_empty_refs_and_missing_fingerprint_fail_closed(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.min_action_gap_seconds = 0
    db_session.commit()

    valid_fp = catalog_fixture.get_snapshot().items_by_sku["CL-DL-5420-01"].commercial_fingerprint()
    valid_snap = json.dumps({"CL-DL-5420-01": valid_fp})

    incomplete_fp = dict(valid_fp)
    del incomplete_fp["battery_test"]

    bad_cases: list[tuple[str, str, str | None]] = [
        ("malformed_skus", "{not-json", valid_snap),
        ("string_skus", '"CL-DL-5420-01"', valid_snap),
        ("object_skus", '{"sku": "CL-DL-5420-01"}', valid_snap),
        ("empty_skus", "[]", valid_snap),
        ("blank_sku", '[""]', valid_snap),
        ("non_str_sku", "[123]", valid_snap),
        ("missing_snap", '["CL-DL-5420-01"]', None),
        ("malformed_snap", '["CL-DL-5420-01"]', "{bad-json"),
        ("list_snap", '["CL-DL-5420-01"]', json.dumps([valid_fp])),
        ("empty_snap_map", '["CL-DL-5420-01"]', "{}"),
        ("missing_sku_in_map", '["CL-DL-5420-01", "CL-DL-7420-02"]', valid_snap),
        ("missing_fp_field", '["CL-DL-5420-01"]', json.dumps({"CL-DL-5420-01": incomplete_fp})),
    ]

    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_imp11_bad")
    assert lock is not None
    validator = catalog_fixture.make_task_validator()

    for idx, (label, refs_json, snap_json) in enumerate(bad_cases):
        author_id = f"auth_bad_{idx}"
        task = _make_group_comment_task(
            db_session,
            task_id=f"tsk_bad_{label}",
            author_id=author_id,
            referenced_skus_json=refs_json,
            catalog_snapshot_json=snap_json,
        )
        leased = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_imp11_bad")
        assert leased is not None and leased.task_id == task.id

        ok, reason = authorize_dispatch(
            db_session,
            task_id=task.id,
            worker_id="w_imp11_bad",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock.lock_generation,
            pre_send_catalog_validator=validator,
        )
        assert ok is False, f"Case {label} must fail closed, got ok=True"
        assert reason.startswith("BLOCKED_CATALOG_"), f"Case {label} unexpected reason: {reason}"
        db_session.refresh(task)
        assert task.status == TaskStatus.BLOCKED_CATALOG_CHANGED.value
        assert db_session.get(AuthorLead, author_id) is None

    # Empty referenced_skus also blocked for AI GROUP_POST and PAGE_POST
    for post_type in (TaskType.GROUP_POST.value, TaskType.PAGE_POST.value):
        t_post = Task(
            id=f"tsk_empty_{post_type.lower()}",
            account_id="acc_sale_1",
            origin=TaskOrigin.AI.value,
            type=post_type,
            priority=15,
            idempotency_key=f"post:empty:{post_type}",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"group_id": "grp_sv", "target_id": "grp_sv", "text": "Post"}),
            referenced_skus_json="[]",
            catalog_snapshot_json=None,
            expected_policy_v="policy_v1.0",
        )
        db_session.add(t_post)
        db_session.commit()
        leased_p = lease_next_task(
            db_session, account_id="acc_sale_1", worker_id="w_imp11_bad", allowed_types=[post_type]
        )
        assert leased_p is not None and leased_p.task_id == t_post.id
        ok_p, reason_p = authorize_dispatch(
            db_session,
            task_id=t_post.id,
            worker_id="w_imp11_bad",
            task_lease_generation=leased_p.lease_generation,
            account_lock_generation=lock.lock_generation,
            pre_send_catalog_validator=validator,
        )
        assert ok_p is False
        assert "empty_referenced_skus" in reason_p


def test_imp11_model_name_and_battery_test_changes_block_pre_send(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.min_action_gap_seconds = 0
    db_session.commit()

    _p1, t_model = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_IMP11_MODEL",
        author_id="auth_imp11_model",
        author_name="Khách Model",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    _p2, t_batt = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_IMP11_BATT",
        author_id="auth_imp11_batt",
        author_name="Khách Battery",
        content_text="Cần tìm laptop tầm 12tr văn phòng",
    )
    assert t_model is not None and t_batt is not None
    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_imp11_drift")
    assert lock is not None

    # 1. model_name changes while price/status/specs/warranty remain unchanged -> BLOCKED
    model_changed_rows = [
        dict(r, model_name=f"{r['model_name']} New Gen")
        for r in _SAMPLE_ROWS
    ]
    catalog_fixture.set_snapshot_from_rows(model_changed_rows, policy_version="policy_v1.0")
    lease_m = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_imp11_drift")
    assert lease_m is not None and lease_m.task_id == t_model.id
    ok_m, reason_m = authorize_dispatch(
        db_session,
        task_id=t_model.id,
        worker_id="w_imp11_drift",
        task_lease_generation=lease_m.lease_generation,
        account_lock_generation=lock.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok_m is False
    assert "model_name" in reason_m
    db_session.refresh(t_model)
    assert t_model.status == TaskStatus.BLOCKED_CATALOG_CHANGED.value
    assert db_session.get(AuthorLead, "auth_imp11_model") is None

    # 2. battery_test changes (None -> tested or tested -> shorter) -> BLOCKED
    batt_changed_rows = [
        dict(r, battery_test="Pin thực tế ~2h")
        for r in _SAMPLE_ROWS
    ]
    catalog_fixture.set_snapshot_from_rows(batt_changed_rows, policy_version="policy_v1.0")
    lease_b = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_imp11_drift")
    assert lease_b is not None and lease_b.task_id == t_batt.id
    ok_b, reason_b = authorize_dispatch(
        db_session,
        task_id=t_batt.id,
        worker_id="w_imp11_drift",
        task_lease_generation=lease_b.lease_generation,
        account_lock_generation=lock.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok_b is False
    assert "battery_test" in reason_b
    db_session.refresh(t_batt)
    assert t_batt.status == TaskStatus.BLOCKED_CATALOG_CHANGED.value
    assert db_session.get(AuthorLead, "auth_imp11_batt") is None


def test_imp11_refresh_exception_marks_fresh_cache_stale_and_recovers_only_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    t0 = datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)
    missing_csv = tmp_path / "nonexistent_real_catalog.csv"

    # 1. Missing real source with no snapshot -> verify_pre_send returns blocked reason (no exception, no sample fallback)
    empty_adapter = CatalogAdapter(csv_path=missing_csv, policy_version="policy_v1.0")
    dummy_fp = {
        "sku": "CL-DL-5420-01",
        "model_name": "Dell Latitude 5420",
        "specs_summary": "i5-1135G7 / RAM 16GB / SSD 256GB",
        "price_vnd": 10500000,
        "status": "CON_HANG",
        "warranty_note": "BH 6 tháng",
        "battery_test": None,
        "policy_version": "policy_v1.0",
    }
    ok_missing, reason_missing = empty_adapter.verify_pre_send(
        referenced_skus=["CL-DL-5420-01"],
        original_snapshot_map={"CL-DL-5420-01": dummy_fp},
        expected_policy_version="policy_v1.0",
        now=t0,
    )
    assert ok_missing is False
    assert reason_missing is not None and reason_missing.startswith("BLOCKED_CATALOG_STALE")
    assert empty_adapter.is_stale(now=t0) is True

    # 2. Fresh cache (< 30 min) when refresh throws -> UI snapshot kept, commercial validation becomes STALE
    adapter = CatalogAdapter(
        csv_path=missing_csv,
        cache_ttl_seconds=300,
        stale_seconds=1800,
        policy_version="policy_v1.0",
    )
    snap0 = adapter.set_snapshot_from_rows(_SAMPLE_ROWS, policy_version="policy_v1.0", fetched_at=t0)
    orig_map = {"CL-DL-5420-01": snap0.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()}

    t_after_ttl = t0 + timedelta(minutes=6)  # > 5m TTL, but still < 30m stale threshold
    ui_snap = adapter.get_snapshot(now=t_after_ttl)
    assert ui_snap.snapshot_version == snap0.snapshot_version  # Snapshot retained for UI
    assert adapter.last_refresh_error is not None
    assert adapter.is_stale(now=t_after_ttl) is True

    ok_fail, reason_fail = adapter.verify_pre_send(
        referenced_skus=["CL-DL-5420-01"],
        original_snapshot_map=orig_map,
        expected_policy_version="policy_v1.0",
        now=t_after_ttl,
    )
    assert ok_fail is False
    assert reason_fail is not None and "BLOCKED_CATALOG_STALE" in reason_fail

    # 3. Only a subsequent successful refresh clears the refresh error
    t_recover = t0 + timedelta(minutes=7)

    def _successful_refresh(now: datetime | None = None):
        return adapter.set_snapshot_from_rows(
            _SAMPLE_ROWS, policy_version="policy_v1.0", fetched_at=now or t_recover
        )

    monkeypatch.setattr(adapter, "load_from_csv", _successful_refresh)
    ok_rec, reason_rec = adapter.verify_pre_send(
        referenced_skus=["CL-DL-5420-01"],
        original_snapshot_map=orig_map,
        expected_policy_version="policy_v1.0",
        now=t_recover,
    )
    assert ok_rec is True and reason_rec is None
    assert adapter.last_refresh_error is None
    assert adapter.is_stale(now=t_recover) is False


def test_imp11_missing_validator_no_payload_bypass_validator_exception_and_no_io_under_locks(
    db_session: Session, catalog_fixture: CatalogAdapter, monkeypatch: pytest.MonkeyPatch
):
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    publisher = MetaPagesPublisher(page_id="page_1", access_token="tok_1")
    consultant = MessengerAIConsultant(catalog_adapter=catalog_fixture)

    # 1. Missing validator blocks AI GROUP_COMMENT even if payload contains bypass-looking flags
    snap = catalog_fixture.get_snapshot()
    fp = snap.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()
    t_bypass = _make_group_comment_task(
        db_session,
        task_id="tsk_missing_val_cmt",
        author_id="auth_missing_val",
        referenced_skus_json=json.dumps(["CL-DL-5420-01"]),
        catalog_snapshot_json=json.dumps({"CL-DL-5420-01": fp}),
        payload_extra={"skip_catalog_check": True, "non_commercial": True},
    )
    lock1 = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_imp11_gate")
    assert lock1 is not None
    lease1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_imp11_gate")
    assert lease1 is not None and lease1.task_id == t_bypass.id

    ok_miss, reason_miss = authorize_dispatch(
        db_session,
        task_id=t_bypass.id,
        worker_id="w_imp11_gate",
        task_lease_generation=lease1.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=None,
    )
    assert ok_miss is False
    assert reason_miss == "PRE_SEND_CATALOG_VALIDATOR_REQUIRED"
    db_session.refresh(t_bypass)
    assert t_bypass.status == TaskStatus.LEASED.value
    assert db_session.get(AuthorLead, "auth_missing_val") is None

    # 2. Missing validator also blocks AI PAGE_POST and AI MESSENGER_SEND with catalog metadata
    _plan, t_page = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="PAGE",
        target_id="page_1",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    lease_page = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_imp11_gate",
        allowed_types=[TaskType.PAGE_POST.value],
    )
    assert lease_page is not None and lease_page.task_id == t_page.id
    ok_page, reason_page = authorize_dispatch(
        db_session,
        task_id=t_page.id,
        worker_id="w_imp11_gate",
        task_lease_generation=lease_page.lease_generation,
        account_lock_generation=lock1.lock_generation,
        pre_send_catalog_validator=None,
    )
    assert ok_page is False
    assert reason_page == "PRE_SEND_CATALOG_VALIDATOR_REQUIRED"

    conv = Conversation(
        id="conv_imp11_ai",
        channel_type="PERSONAL",
        account_id="acc_sale_2",
        external_thread_id="th_imp11_ai",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.commit()
    ai_res = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv.id,
        customer_text="Tầm 12tr có máy Dell nào sẵn hàng không shop?",
    )
    assert ai_res["task_id"] is not None
    lock2 = acquire_account_lock(db_session, account_id="acc_sale_2", worker_id="w_imp11_msg")
    assert lock2 is not None
    lease_msg = lease_next_task(
        db_session,
        account_id="acc_sale_2",
        worker_id="w_imp11_msg",
        allowed_types=[TaskType.MESSENGER_SEND.value],
    )
    assert lease_msg is not None and lease_msg.task_id == ai_res["task_id"]
    ok_msg, reason_msg = authorize_dispatch(
        db_session,
        task_id=lease_msg.task_id,
        worker_id="w_imp11_msg",
        task_lease_generation=lease_msg.lease_generation,
        account_lock_generation=lock2.lock_generation,
        pre_send_catalog_validator=None,
    )
    assert ok_msg is False
    assert reason_msg == "PRE_SEND_CATALOG_VALIDATOR_REQUIRED"

    # 3. Built-in validator prepares catalog BEFORE row locks and performs zero CSV/HTTP I/O inside gate
    t0 = utcnow()
    refresh_calls = 0

    def _counting_refresh(now: datetime | None = None):
        nonlocal refresh_calls
        refresh_calls += 1
        return catalog_fixture.set_snapshot_from_rows(
            _SAMPLE_ROWS, policy_version="policy_v1.0", fetched_at=now or t0
        )

    catalog_fixture.set_snapshot_from_rows(
        _SAMPLE_ROWS,
        policy_version="policy_v1.0",
        fetched_at=t0 - timedelta(minutes=10),
    )
    monkeypatch.setattr(catalog_fixture, "load_from_csv", _counting_refresh)
    prepared_validator = catalog_fixture.make_task_validator(now=t0)
    assert refresh_calls == 1

    def _forbid_io_under_locks(now: datetime | None = None):
        raise AssertionError("Built-in validator must NOT perform CSV/HTTP I/O inside DB locks")

    monkeypatch.setattr(catalog_fixture, "load_from_csv", _forbid_io_under_locks)
    ok_msg_valid, reason_msg_valid = authorize_dispatch(
        db_session,
        task_id=lease_msg.task_id,
        worker_id="w_imp11_msg",
        task_lease_generation=lease_msg.lease_generation,
        account_lock_generation=lock2.lock_generation,
        pre_send_catalog_validator=prepared_validator,
    )
    assert ok_msg_valid is True and reason_msg_valid == "AUTHORIZED_SENDING"

    # 4. Validator exception fails closed AND still verifies lease before mutating task status
    t_now = utcnow()
    clock = {"now": t_now}
    monkeypatch.setattr(engine_mod, "utcnow", lambda: clock["now"])
    catalog_fixture.set_snapshot_from_rows(_SAMPLE_ROWS, policy_version="policy_v1.0", fetched_at=t_now)

    _p_exc, t_exc = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_IMP11_EXC",
        author_id="auth_imp11_exc",
        author_name="Khách Exc",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert t_exc is not None
    lock_exc = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_imp11_gate", ttl_seconds=60)
    assert lock_exc is not None
    lease_exc = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_imp11_gate",
        lease_seconds=10,
        allowed_types=[TaskType.GROUP_COMMENT.value],
    )
    assert lease_exc is not None and lease_exc.task_id == t_exc.id

    # 4a. Lease expires before exception -> rollback without mutating task.status
    def _expiring_raising_validator(_task: Task) -> tuple[bool, str | None]:
        clock["now"] = t_now + timedelta(seconds=20)
        raise RuntimeError("validator_exploded_after_expiry")

    ok_exp, reason_exp = authorize_dispatch(
        db_session,
        task_id=t_exc.id,
        worker_id="w_imp11_gate",
        task_lease_generation=lease_exc.lease_generation,
        account_lock_generation=lock_exc.lock_generation,
        pre_send_catalog_validator=_expiring_raising_validator,
    )
    assert ok_exp is False
    assert reason_exp == "TASK_LEASE_INVALID_OR_EXPIRED"
    db_session.refresh(t_exc)
    assert t_exc.status == TaskStatus.LEASED.value
    assert db_session.get(AuthorLead, "auth_imp11_exc") is None

    # 4b. Lease still valid when validator raises -> fail closed to BLOCKED_CATALOG_CHANGED, no AuthorLead
    clock["now"] = t_now

    def _raising_validator(_task: Task) -> tuple[bool, str | None]:
        raise RuntimeError("validator_boom")

    ok_boom, reason_boom = authorize_dispatch(
        db_session,
        task_id=t_exc.id,
        worker_id="w_imp11_gate",
        task_lease_generation=lease_exc.lease_generation,
        account_lock_generation=lock_exc.lock_generation,
        pre_send_catalog_validator=_raising_validator,
    )
    assert ok_boom is False
    assert "BLOCKED_CATALOG_VALIDATOR_ERROR" in reason_boom
    db_session.refresh(t_exc)
    assert t_exc.status == TaskStatus.BLOCKED_CATALOG_CHANGED.value
    assert db_session.get(AuthorLead, "auth_imp11_exc") is None


def test_imp11_human_noncommercial_messenger_exempt_even_with_missing_or_broken_catalog(
    db_session: Session, tmp_path: Path
):
    human_ev = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_1",
        external_thread_id="th_imp11_human",
        external_msg_id="m_imp11_human_1",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Dạ em gửi ảnh thật máy cho anh ngay ạ!",
    )
    assert human_ev.created_task_id is not None

    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_human_ok")
    assert lock is not None
    leased = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_human_ok",
        allowed_types=[TaskType.MESSENGER_SEND.value],
    )
    assert leased is not None and leased.task_id == human_ev.created_task_id

    # Succeeds via FakeTransport with NO catalog_adapter at all
    transport = FakeTransport()
    ok_no_adapter, _ = transport.execute_leased_task(
        db_session,
        task_id=leased.task_id,
        worker_id="w_human_ok",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
        catalog_adapter=None,
    )
    assert ok_no_adapter is True

    # Also succeeds when a broken/missing catalog adapter's validator IS attached
    human_ev2 = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_1",
        external_thread_id="th_imp11_human",
        external_msg_id="m_imp11_human_2",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Anh xem giúp em ảnh vừa gửi nhé!",
    )
    assert human_ev2.created_task_id is not None
    leased2 = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_human_ok",
        allowed_types=[TaskType.MESSENGER_SEND.value],
    )
    assert leased2 is not None and leased2.task_id == human_ev2.created_task_id

    broken_adapter = CatalogAdapter(csv_path=tmp_path / "missing_catalog.csv")
    ok_broken, _ = transport.execute_leased_task(
        db_session,
        task_id=leased2.task_id,
        worker_id="w_human_ok",
        task_lease_generation=leased2.lease_generation,
        account_lock_generation=lock.lock_generation,
        catalog_adapter=broken_adapter,
    )
    assert ok_broken is True
