"""IMP-07a Offline Regressions: STOP_ALL bootstrap, fencing proof, stale completion & probe mismatch."""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

import app.api as api_mod
import app.core.engine as engine_mod
from app.catalog.adapter import CatalogAdapter
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    ensure_stop_all_flag_bootstrapped,
    is_stop_all_enabled,
    lease_next_task,
    post_restore_quarantine,
    release_account_lock,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountLock,
    AuthorLead,
    Base,
    Conversation,
    DiscoveredPost,
    FacebookGroup,
    HandoffState,
    OutboundDispatch,
    SyncState,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import init_db, make_engine
from app.supervisor import PlaywrightSupervisor


class _ClosableMock:
    def __init__(self, *, fail: bool = False, return_value: Any = None) -> None:
        self.fail = fail
        self.return_value = return_value
        self.close_calls = 0

    def close(self) -> Any:
        self.close_calls += 1
        if self.fail:
            raise RuntimeError("browser close failed")
        return self.return_value


def test_stop_all_bootstrap_defaults_true_and_set_stop_all_handles_absent_row(tmp_path):
    # 1. init_db bootstraps STOP_ALL = TRUE (fail-closed)
    eng_init = make_engine(f"sqlite:///{tmp_path / 'stop_init.sqlite'}")
    init_db(eng_init)
    SessInit = sessionmaker(bind=eng_init, autoflush=False, autocommit=False, expire_on_commit=False)
    with SessInit() as db:
        flag = db.get(SystemFlag, "STOP_ALL")
        assert flag is not None and flag.value == "TRUE"
        assert is_stop_all_enabled(db) is True
    eng_init.dispose()

    # 2. seed_initial_demo_data bootstraps STOP_ALL = TRUE and never overwrites explicit FALSE
    eng_seed = make_engine(f"sqlite:///{tmp_path / 'stop_seed.sqlite'}")
    Base.metadata.create_all(bind=eng_seed)
    SessSeed = sessionmaker(bind=eng_seed, autoflush=False, autocommit=False, expire_on_commit=False)
    with SessSeed() as db:
        api_mod.seed_initial_demo_data(db)
        assert is_stop_all_enabled(db) is True
        set_stop_all(db, False, actor="operator")
        assert is_stop_all_enabled(db) is False

        # Re-running bootstrap/seed must NOT overwrite existing FALSE
        ensure_stop_all_flag_bootstrapped(db, default_value="TRUE")
        db.commit()
        api_mod.seed_initial_demo_data(db)
        assert is_stop_all_enabled(db) is False

        # Deleting STOP_ALL row denies work immediately; set_stop_all recreates row safely
        db.query(SystemFlag).filter_by(key="STOP_ALL").delete()
        db.commit()
        assert is_stop_all_enabled(db) is True
        set_stop_all(db, False, actor="operator")
        assert is_stop_all_enabled(db) is False
        set_stop_all(db, True, actor="operator")
        assert is_stop_all_enabled(db) is True
    eng_seed.dispose()


@pytest.mark.parametrize("claimant", ["new-worker", "old-worker"])
@pytest.mark.parametrize("callback_mode", ["false", "none", "int_one", "str_ok", "raise"])
def test_expired_lock_reclaim_denies_non_true_or_raising_callback_including_same_owner(
    db_session: Session,
    claimant: str,
    callback_mode: str,
):
    old = acquire_account_lock(db_session, "acc_sale_1", "old-worker", ttl_seconds=30)
    assert old is not None
    row = db_session.get(AccountLock, "acc_sale_1")
    assert row is not None
    row.lock_until = utcnow() - timedelta(seconds=5)
    db_session.commit()

    def _cb(_acc: str, _owner: str, _gen: int) -> Any:
        if callback_mode == "false":
            return False
        if callback_mode == "none":
            return None
        if callback_mode == "int_one":
            return 1
        if callback_mode == "str_ok":
            return "ok"
        raise RuntimeError("fence failure")

    reclaimed = acquire_account_lock(
        db_session,
        "acc_sale_1",
        claimant,
        ttl_seconds=30,
        fence_callback=_cb,
    )
    assert reclaimed is None
    db_session.refresh(row)
    assert row.lock_owner == "old-worker"
    assert row.lock_generation == old.lock_generation


def test_expired_lock_reclaim_recomputes_ttl_after_fencing(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = utcnow()
    clock = {"now": t0}
    monkeypatch.setattr(engine_mod, "utcnow", lambda: clock["now"])

    old = acquire_account_lock(db_session, "acc_sale_1", "old-worker", ttl_seconds=10)
    assert old is not None

    # Advance clock past expiry
    clock["now"] = t0 + timedelta(seconds=20)

    def _slow_fence(acc_id: str, owner: str, gen: int) -> bool:
        assert (acc_id, owner, gen) == ("acc_sale_1", "old-worker", old.lock_generation)
        # Simulate fencing taking 7 seconds
        clock["now"] = t0 + timedelta(seconds=27)
        return True

    new = acquire_account_lock(
        db_session,
        "acc_sale_1",
        "old-worker",  # Same worker_id with expired generation still requires fencing
        ttl_seconds=30,
        fence_callback=_slow_fence,
    )
    assert new is not None
    assert new.lock_generation == old.lock_generation + 1
    assert new.fenced_previous_owner == "old-worker"
    assert new.fenced_previous_generation == old.lock_generation
    # TTL must be calculated from post-fencing timestamp (t0 + 27s + 30s = t0 + 57s)
    assert new.lock_until == t0 + timedelta(seconds=57)


def test_supervisor_fence_requires_exact_match_and_successful_close(
    db_session: Session,
    tmp_path,
):
    sup = PlaywrightSupervisor(profiles_base_dir=str(tmp_path))

    # Registered without closable context -> RAM is_closed cannot serve as proof
    no_ctx_handle = sup.register_context("acc_sale_1", "w1", 1)
    no_ctx_handle.is_closed = True
    assert sup.fence_callback("acc_sale_1", "w1", 1) is False

    # Registered with real mock closable -> exact (account_id, owner, generation) required
    failing_ctx = _ClosableMock(fail=True)
    sup.register_context("acc_sale_1", "w1", 1, browser_context=failing_ctx)
    assert sup.fence_callback("acc_sale_2", "w1", 1) is False
    assert sup.fence_callback("acc_sale_1", "other", 1) is False
    assert sup.fence_callback("acc_sale_1", "w1", 2) is False
    assert failing_ctx.close_calls == 0

    # Exact match but close() raises -> returns False, lock not reclaimed
    old = acquire_account_lock(db_session, "acc_sale_1", "w1", ttl_seconds=30)
    assert old is not None and old.lock_generation == 1
    row = db_session.get(AccountLock, "acc_sale_1")
    assert row is not None
    row.lock_until = utcnow() - timedelta(seconds=2)
    db_session.commit()

    assert (
        acquire_account_lock(db_session, "acc_sale_1", "w2", fence_callback=sup.fence_callback)
        is None
    )
    assert failing_ctx.close_calls == 1
    db_session.refresh(row)
    assert row.lock_owner == "w1" and row.lock_generation == 1

    # Replace with explicit-False close -> must deny without setting is_closed or fenced_history
    false_ctx = _ClosableMock(return_value=False)
    h_false = sup.register_context("acc_sale_1", "w1", 1, browser_context=false_ctx)
    assert sup.fence_callback("acc_sale_1", "w1", 1) is False
    assert false_ctx.close_calls == 1
    assert h_false.is_closed is False
    assert len(sup.fenced_history) == 0

    # Replace with working closable (native sync close returns None) -> exact match closes and returns True
    good_ctx = _ClosableMock(fail=False, return_value=None)
    sup.register_context("acc_sale_1", "w1", 1, browser_context=good_ctx)
    reclaimed = acquire_account_lock(
        db_session, "acc_sale_1", "w2", fence_callback=sup.fence_callback
    )
    assert reclaimed is not None
    assert reclaimed.lock_generation == 2
    assert reclaimed.lock_owner == "w2"
    assert good_ctx.close_calls == 1
    assert sup.is_fenced("acc_sale_1", "w1", 1) is True


def test_release_account_lock_requires_verified_close_and_bumps_next_generation(
    db_session: Session,
    tmp_path,
):
    sup = PlaywrightSupervisor(profiles_base_dir=str(tmp_path))
    lock1 = acquire_account_lock(db_session, "acc_sale_1", "w_rel_1", ttl_seconds=30)
    assert lock1 is not None and lock1.lock_generation == 1
    ctx1 = _ClosableMock()
    sup.register_context("acc_sale_1", "w_rel_1", lock1.lock_generation, browser_context=ctx1)
    row = db_session.get(AccountLock, "acc_sale_1")
    assert row is not None

    # Denials: missing callback, False/None/raising callback, wrong owner/gen, blank owner -> no mutation
    for bad_cb in (
        None,
        lambda _a, _o, _g: False,
        lambda _a, _o, _g: None,
        lambda _a, _o, _g: (_ for _ in ()).throw(RuntimeError("close boom")),
    ):
        assert (
            release_account_lock(
                db_session, "acc_sale_1", "w_rel_1", lock1.lock_generation, fence_callback=bad_cb
            )
            is False
        )
        db_session.refresh(row)
        assert row.lock_owner == "w_rel_1" and row.lock_generation == 1

    assert (
        release_account_lock(
            db_session, "acc_sale_1", "wrong-worker", lock1.lock_generation, fence_callback=sup.fence_callback
        )
        is False
    )
    assert (
        release_account_lock(
            db_session, "acc_sale_1", "   ", lock1.lock_generation, fence_callback=sup.fence_callback
        )
        is False
    )
    assert (
        release_account_lock(
            db_session, "acc_sale_1", "w_rel_1", lock1.lock_generation + 1, fence_callback=sup.fence_callback
        )
        is False
    )
    assert ctx1.close_calls == 0

    # Verified release closes mock context and clears owner
    assert (
        release_account_lock(
            db_session, "acc_sale_1", "w_rel_1", lock1.lock_generation, fence_callback=sup.fence_callback
        )
        is True
    )
    assert ctx1.close_calls == 1
    db_session.refresh(row)
    assert row.lock_owner is None and row.lock_generation == 1

    # Reclaiming after verified release grants a fresh bumped generation
    lock2 = acquire_account_lock(db_session, "acc_sale_1", "w_rel_2", ttl_seconds=30)
    assert lock2 is not None
    assert lock2.lock_owner == "w_rel_2"
    assert lock2.lock_generation == 2


def test_unexpired_same_owner_renewal_preserves_generation_and_validates_inputs(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = utcnow()
    clock = {"now": t0}
    monkeypatch.setattr(engine_mod, "utcnow", lambda: clock["now"])

    first = acquire_account_lock(db_session, "acc_sale_1", "w_renew", ttl_seconds=30)
    assert first is not None and first.lock_generation == 1
    clock["now"] = t0 + timedelta(seconds=10)
    second = acquire_account_lock(db_session, "acc_sale_1", "w_renew", ttl_seconds=30)
    assert second is not None
    assert second.lock_generation == first.lock_generation == 1
    assert second.lock_until == t0 + timedelta(seconds=40)

    for bad_worker in ("", "   "):
        with pytest.raises(ValueError):
            acquire_account_lock(db_session, "acc_sale_1", bad_worker, ttl_seconds=30)
        with pytest.raises(ValueError):
            lease_next_task(db_session, "acc_sale_1", bad_worker, lease_seconds=30)

    for bad_ttl in (0, -5, True):
        with pytest.raises(ValueError):
            acquire_account_lock(db_session, "acc_sale_1", "w_renew", ttl_seconds=bad_ttl)
        with pytest.raises(ValueError):
            lease_next_task(db_session, "acc_sale_1", "w_renew", lease_seconds=bad_ttl)


def test_complete_task_dispatch_enforces_worker_generation_and_reclaim_proof(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    tmp_path,
):
    sup = PlaywrightSupervisor(profiles_base_dir=str(tmp_path))
    snap = catalog_fixture.get_snapshot()
    fp = snap.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()

    dp = DiscoveredPost(
        id="dp_comp_1",
        fb_post_id="P_COMP_1",
        group_id="grp_sv",
        author_id="auth_comp_1",
        author_name="Khách Comp",
        content_text="Tìm máy Dell 10tr",
        assigned_account_id="acc_sale_1",
    )
    task = Task(
        id="tsk_comp_1",
        account_id="acc_sale_1",
        discovered_post_id=dp.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        idempotency_key="comment:P_COMP_1",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"group_id": "grp_sv", "fb_post_id": "P_COMP_1", "author_id": "auth_comp_1"}),
        referenced_skus_json=json.dumps(["CL-DL-5420-01"]),
        catalog_snapshot_json=json.dumps({"CL-DL-5420-01": fp}),
        expected_policy_v=catalog_fixture.policy_version,
    )
    disp = OutboundDispatch(
        dispatch_id="dsp_comp_1",
        task_id=task.id,
        channel_type="GROUP",
        account_id="acc_sale_1",
        source_id="br:dsp_comp_1",
        delivery_status="queued",
    )
    db_session.add(dp)
    db_session.flush()
    db_session.add(task)
    db_session.flush()
    db_session.add(disp)
    db_session.commit()

    lock_a = acquire_account_lock(db_session, "acc_sale_1", "worker_a", ttl_seconds=30)
    assert lock_a is not None
    sup.register_context("acc_sale_1", "worker_a", lock_a.lock_generation, browser_context=_ClosableMock())
    lease_a = lease_next_task(db_session, "acc_sale_1", "worker_a", lease_seconds=30)
    assert lease_a is not None

    ok, reason = authorize_dispatch(
        db_session,
        task_id=task.id,
        worker_id="worker_a",
        task_lease_generation=lease_a.lease_generation,
        account_lock_generation=lock_a.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok is True and reason == "AUTHORIZED_SENDING"

    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None and acc1.comments_sent_today == 1

    # Mismatched worker / lease_generation / lock_generation -> denied without mutating Task/OutboundDispatch/Account
    for bad_worker, bad_lease_gen, bad_lock_gen in (
        ("wrong", lease_a.lease_generation, lock_a.lock_generation),
        ("worker_a", lease_a.lease_generation + 1, lock_a.lock_generation),
        ("worker_a", lease_a.lease_generation, lock_a.lock_generation + 1),
    ):
        with pytest.raises(ValueError):
            complete_task_dispatch(
                db_session,
                task.id,
                TaskStatus.SUCCEEDED,
                worker_id=bad_worker,
                task_lease_generation=bad_lease_gen,
                account_lock_generation=bad_lock_gen,
                external_msg_id="ext_bad",
            )
        db_session.refresh(task)
        db_session.refresh(disp)
        db_session.refresh(acc1)
        assert task.status == TaskStatus.SENDING.value
        assert disp.delivery_status == "sending"
        assert disp.external_msg_id is None
        assert acc1.comments_sent_today == 1

    # Expire & reclaim AccountLock by worker_b -> stale completion by worker_a MUST be denied even though Task is SENDING
    lock_row = db_session.get(AccountLock, "acc_sale_1")
    assert lock_row is not None
    lock_row.lock_until = utcnow() - timedelta(seconds=5)
    db_session.commit()
    lock_b = acquire_account_lock(db_session, "acc_sale_1", "worker_b", fence_callback=sup.fence_callback)
    assert lock_b is not None and lock_b.lock_generation == lock_a.lock_generation + 1

    with pytest.raises(ValueError, match="stale or mismatched account lock"):
        complete_task_dispatch(
            db_session,
            task.id,
            TaskStatus.SUCCEEDED,
            worker_id="worker_a",
            task_lease_generation=lease_a.lease_generation,
            account_lock_generation=lock_a.lock_generation,
            external_msg_id="ext_stale_a",
        )
    db_session.refresh(task)
    db_session.refresh(disp)
    assert task.status == TaskStatus.SENDING.value
    assert disp.delivery_status == "sending"
    assert disp.external_msg_id is None

    # Quarantine guard stays enforced even with matching worker proof
    t_quar = Task(
        id="tsk_comp_quar",
        account_id="acc_sale_1",
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="msg:quar_check",
        status=TaskStatus.SENDING.value,
        lease_owner="worker_b",
        lease_generation=3,
        created_at=utcnow() - timedelta(hours=1),
    )
    db_session.add(t_quar)
    db_session.commit()
    post_restore_quarantine(db_session, enforce_stop_all=False)
    with pytest.raises(ValueError, match="expected SENDING"):
        complete_task_dispatch(
            db_session,
            t_quar.id,
            TaskStatus.SUCCEEDED,
            worker_id="worker_b",
            task_lease_generation=3,
            account_lock_generation=lock_b.lock_generation,
        )
    db_session.refresh(t_quar)
    assert t_quar.status == TaskStatus.QUARANTINED_RESTORE.value


@pytest.mark.parametrize(
    "mutation_kind",
    ["account_id", "conversation_id", "type", "discovered_post_group_id"],
)
def test_authorize_dispatch_probe_mismatch_rolls_back_without_mutating(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
    mutation_kind: str,
):
    bind = db_session.get_bind()
    snap = catalog_fixture.get_snapshot()
    fp = snap.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()

    grp_other = FacebookGroup(
        id="grp_other_unlocked",
        fb_group_id="fb_grp_other_99",
        name="Other Group",
        allow_comment=True,
        allow_post=True,
        assigned_account_id="acc_sale_1",
    )
    conv_other = Conversation(
        id="conv_other_probe",
        channel_type="PERSONAL",
        account_id="acc_sale_1",
        external_thread_id="th_other_probe",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
    )
    dp = DiscoveredPost(
        id=f"dp_probe_{mutation_kind}",
        fb_post_id=f"P_PROBE_{mutation_kind}",
        group_id="grp_sv",
        author_id=f"auth_probe_{mutation_kind}",
        author_name="Khách Probe",
        content_text="Tìm máy Dell 10tr",
        assigned_account_id="acc_sale_1",
    )
    task = Task(
        id=f"tsk_probe_{mutation_kind}",
        account_id="acc_sale_1",
        discovered_post_id=dp.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        idempotency_key=f"comment:P_PROBE_{mutation_kind}",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"group_id": "grp_sv", "fb_post_id": dp.fb_post_id, "author_id": dp.author_id}),
        referenced_skus_json=json.dumps(["CL-DL-5420-01"]),
        catalog_snapshot_json=json.dumps({"CL-DL-5420-01": fp}),
        expected_policy_v=catalog_fixture.policy_version,
    )
    db_session.add_all([grp_other, conv_other, dp])
    db_session.flush()
    db_session.add(task)
    db_session.commit()

    lock = acquire_account_lock(db_session, "acc_sale_1", "w_probe", ttl_seconds=30)
    assert lock is not None
    lease = lease_next_task(db_session, "acc_sale_1", "w_probe", lease_seconds=30)
    assert lease is not None

    real_is_stop_all = engine_mod.is_stop_all_enabled
    mutated = {"done": False}

    def _mutate_between_probe_and_lock(sess: Session, *, for_share: bool = False) -> bool:
        if not mutated["done"]:
            mutated["done"] = True
            # End unlocked probe read on SQLite so separate writer session can commit
            sess.rollback()
            with Session(bind) as writer:
                if mutation_kind == "account_id":
                    t_w = writer.get(Task, task.id)
                    assert t_w is not None
                    t_w.account_id = "acc_sale_2"
                elif mutation_kind == "conversation_id":
                    t_w = writer.get(Task, task.id)
                    assert t_w is not None
                    t_w.conversation_id = conv_other.id
                elif mutation_kind == "type":
                    t_w = writer.get(Task, task.id)
                    assert t_w is not None
                    t_w.type = TaskType.GROUP_POST.value
                elif mutation_kind == "discovered_post_group_id":
                    dp_w = writer.get(DiscoveredPost, dp.id)
                    assert dp_w is not None
                    dp_w.group_id = grp_other.id
                writer.commit()
        return real_is_stop_all(sess, for_share=for_share)

    monkeypatch.setattr(engine_mod, "is_stop_all_enabled", _mutate_between_probe_and_lock)

    ok, reason = authorize_dispatch(
        db_session,
        task_id=task.id,
        worker_id="w_probe",
        task_lease_generation=lease.lease_generation,
        account_lock_generation=lock.lock_generation,
        pre_send_catalog_validator=catalog_fixture.make_task_validator(),
    )
    assert ok is False
    assert reason == "TASK_PROBE_MISMATCH"

    with Session(bind) as verifier:
        fresh_task = verifier.get(Task, task.id)
        assert fresh_task is not None and fresh_task.status == TaskStatus.LEASED.value
        assert verifier.get(AuthorLead, dp.author_id) is None
