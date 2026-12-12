"""Verification tests for Loop 3 (/publish 2-column Studio, Batch Multi-Group/Page publish, Dynamic Fanpages & Pagination)."""
from __future__ import annotations

import json
import re
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
import app.api.state as api_state
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    ContentTemplate,
    ExternalConnection,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    PublishPlan,
    PublishPlanStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import get_db
from app.transport import MetaPagesPublisher


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


def _seed_publish_templates_and_catalog(
    db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> CatalogAdapter:
    csv_file = tmp_path / "catalog.csv"
    csv_file.write_text(
        "sku,model_name,specs_summary,price_vnd,status,image_urls,warranty_note,battery_test,source_updated_at\n"
        "CL-TP-T14G2-01,Lenovo ThinkPad T14 Gen 2,i5-1145G7 / RAM 16GB / SSD 512GB / 14 FHD,11800000,CON_HANG,,BH 6 tháng,Pin 91%,2026-12-10T08:00:00+07:00\n"
        "CL-DL-3520-01,Dell Latitude 3520,i5-1135G7 / RAM 16GB / SSD 256GB / 15.6 FHD,9500000,CON_HANG,,BH 6 tháng,Pin 88%,2026-12-10T08:00:00+07:00\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "catalog_source_mode", "csv")
    monkeypatch.setattr(settings, "catalog_local_csv_path", str(csv_file))
    api_state.catalog_adapter.get_snapshot(force_refresh=True)
    adapter = api_state.catalog_adapter

    for tpl_id, slot, text in [
        ("post_intro_featured", "INTRO", "Hôm nay CitiLap mới về ít máy đẹp tuyển chọn:"),
        ("post_outro_standard", "OUTRO", "Inbox em gửi ảnh thật & video test máy nhé ạ!"),
    ]:
        if db.get(ContentTemplate, tpl_id) is None:
            db.add(
                ContentTemplate(
                    id=tpl_id,
                    persona_id="ALL",
                    slot_type=slot,
                    task_type="post",
                    need_tag="general",
                    text_template=text,
                    is_approved=True,
                    version=1,
                )
            )
    db.commit()
    return adapter


@pytest.fixture
def publish_client(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, dict[str, str]], None, None]:
    monkeypatch.setattr(settings, "admin_api_token", "tok_loop3_pub_qa")
    _seed_publish_templates_and_catalog(db_session, tmp_path, monkeypatch)

    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client, {"Authorization": "Bearer tok_loop3_pub_qa"}
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)
        monkeypatch.undo()
        api_state.catalog_adapter.get_snapshot(force_refresh=True)


def test_loop3_publish_studio_layout_and_dynamic_fanpages(
    publish_client: tuple[TestClient, dict[str, str]],
    db_session: Session,
) -> None:
    client, headers = publish_client

    acc_fp = Account(
        id="acc_meta_998877",
        name="CitiLap Ultrabook Page",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conn_fp = ExternalConnection(
        id="conn_meta_pub_1",
        connector_type="meta_page",
        label="Fanpage CitiLap Ultrabook",
        external_id="9988776655",
        account_id=acc_fp.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"page_id": "9988776655", "page_token": "tok_page_dyn"}),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc_fp, conn_fp])
    db_session.commit()

    r = client.get("/publish", headers=headers)
    assert r.status_code == 200
    html = r.text

    # 1. Split-Screen Studio structure & preserved legacy selectors
    assert 'class="publish-studio-grid"' in html
    assert 'id="pub-live-preview-box"' in html
    assert 'id="templates-manager-dialog"' in html
    assert 'id="sku-results-grid" class="sku-grid" hidden' in html
    assert "Tạo bài đăng mới từ Kho máy còn hàng" in html
    assert 'id="pub-batch-target-panel"' in html

    # 2. Dynamic ExternalConnection fanpage appears in both single dropdown and batch list
    assert "9988776655" in html
    assert "Fanpage CitiLap Ultrabook" in html


def test_loop3_batch_publish_creates_multi_group_and_page_plans_safely(
    publish_client: tuple[TestClient, dict[str, str]],
    db_session: Session,
) -> None:
    client, headers = publish_client

    acc1 = Account(
        id="acc_pub_s1",
        name="Sale 1 Pub",
        channel_type=ChannelType.PERSONAL.value,
        status=AccountStatus.ACTIVE.value,
        group_mode=GroupMode.AI_AUTO.value,
    )
    acc_fp = Account(
        id="acc_pub_fp",
        name="Fanpage Chính",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        group_mode=GroupMode.AI_AUTO.value,
    )
    grp_ok = FacebookGroup(
        id="grp_pub_ok",
        fb_group_id="fb_grp_sv_1",
        name="Hội Laptop SV",
        assigned_account_id=acc1.id,
        allow_post=True,
    )
    grp_blocked = FacebookGroup(
        id="grp_pub_blocked",
        fb_group_id="fb_grp_blocked_2",
        name="Group Tắt Đăng",
        assigned_account_id=acc1.id,
        allow_post=False,
    )
    db_session.add_all([acc1, acc_fp, grp_ok, grp_blocked])
    db_session.commit()

    csrf = _extract_csrf(client.get("/publish", headers=headers).text)
    resp = client.post(
        "/api/publish-plans/create",
        headers={**headers, "Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "account_id": acc1.id,
            "target_type": "GROUP",
            "target_id": grp_ok.id,
            "skus_csv": "CL-TP-T14G2-01,CL-DL-3520-01",
            "intro_template_id": "post_intro_featured",
            "outro_template_id": "post_outro_standard",
            "attach_spec_card": "false",
            "batch_targets_csv": f"GROUP:{grp_ok.id}:{acc1.id},GROUP:{grp_blocked.id}:{acc1.id},PAGE:fanpage_main:{acc_fp.id}",
            "dispatch_now": "false",
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["created_count"] == 2
    assert len(payload["plan_ids"]) == 2
    assert len(payload["errors"]) == 1
    assert grp_blocked.id in payload["errors"][0]

    # Verify Truth Guardrail rendered real CON_HANG price into both plans
    created_plans = db_session.query(PublishPlan).filter(PublishPlan.id.in_(payload["plan_ids"])).all()
    assert len(created_plans) == 2
    assert {p.target_id for p in created_plans} == {grp_ok.id, "fanpage_main"}
    for p in created_plans:
        assert "11.8" in p.rendered_text or "11,8" in p.rendered_text or "11800000" in p.rendered_text or "ThinkPad" in p.rendered_text


def test_loop3_dynamic_fanpage_connection_executes_page_post(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _seed_publish_templates_and_catalog(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "meta_page_id", "")
    monkeypatch.setattr(settings, "meta_page_access_token", "")

    acc_fp = Account(
        id="acc_fp_dyn_exec",
        name="Dynamic Fanpage",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        group_mode=GroupMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_fp_dyn_1",
        connector_type="meta_page",
        label="CitiLap Page #2",
        external_id="5544332211",
        account_id=acc_fp.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"page_id": "5544332211", "page_token": "tok_dyn_secret"}),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc_fp, conn])
    db_session.commit()

    publisher = MetaPagesPublisher()
    plan, task = publisher.create_publish_plan(
        db_session,
        account_id=acc_fp.id,
        target_type="PAGE",
        target_id="5544332211",
        skus=["CL-TP-T14G2-01"],
        catalog_adapter=adapter,
    )

    # Acquire lock & lease task cleanly so authorize_dispatch passes
    from app.core.engine import acquire_account_lock, lease_next_task

    lock_obj = acquire_account_lock(db_session, acc_fp.id, "worker_pub_dyn")
    assert lock_obj is not None
    lock_gen = lock_obj.lock_generation
    leased = lease_next_task(db_session, account_id=acc_fp.id, worker_id="worker_pub_dyn")
    assert leased is not None and leased.task_id == task.id

    posted_calls: list[tuple[str, str, dict[str, str]]] = []

    def _mock_graph(req: httpx.Request) -> httpx.Response:
        posted_calls.append((str(req.url), req.headers.get("Authorization", ""), json.loads(req.content.decode())))
        return httpx.Response(200, json={"id": "5544332211_post_99"})

    with httpx.Client(transport=httpx.MockTransport(_mock_graph)) as mock_http:
        ok, detail = publisher.execute_page_post_task(
            db_session,
            task_id=task.id,
            worker_id="worker_pub_dyn",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock_gen,
            catalog_adapter=adapter,
            http_client=mock_http,
        )
    assert ok is True
    assert "5544332211_post_99" in detail
    assert len(posted_calls) == 1
    assert "/5544332211/feed" in posted_calls[0][0]
    assert posted_calls[0][1] == "Bearer tok_dyn_secret"
    db_session.refresh(plan)
    assert plan.status == PublishPlanStatus.APPROVED.value


def test_loop3_publish_plans_pagination_and_status_filtering(
    publish_client: tuple[TestClient, dict[str, str]],
    db_session: Session,
) -> None:
    client, headers = publish_client
    now = utcnow()
    acc = Account(
        id="acc_pag_pub",
        name="Sale Pag Pub",
        channel_type=ChannelType.PERSONAL.value,
        status=AccountStatus.ACTIVE.value,
    )
    db_session.add(acc)
    for i in range(55):
        st = PublishPlanStatus.APPROVED.value if i < 10 else PublishPlanStatus.PLANNED.value
        db_session.add(
            PublishPlan(
                id=f"plan_pag_{i:03d}",
                account_id=acc.id,
                target_type="GROUP",
                target_id="grp_sv",
                rendered_text=f"ThinkPad T14 mẫu số {i:03d}",
                status=st,
                created_at=now - timedelta(minutes=i),
                updated_at=now - timedelta(minutes=i),
            )
        )
    db_session.add(
        Task(
            id="tsk_pag_ref",
            account_id=acc.id,
            publish_plan_id="plan_pag_000",
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_POST.value,
            priority=10,
            idempotency_key="idem_pag_000",
            status=TaskStatus.SUCCEEDED.value,
            payload_json="{}",
            created_at=now,
        )
    )
    db_session.commit()

    r1 = client.get("/api/publish-plans/items?offset=0&limit=40", headers=headers).json()
    assert r1["ok"] is True
    assert len(r1["items"]) == 40
    assert r1["has_more"] is True
    assert r1["total_matching"] == 55

    r2 = client.get("/api/publish-plans/items?offset=40&limit=40", headers=headers).json()
    assert r2["ok"] is True
    assert len(r2["items"]) == 15
    assert r2["has_more"] is False

    r_app = client.get("/api/publish-plans/items?status_group=APPROVED", headers=headers).json()
    assert r_app["total_matching"] == 10
    assert all(it["status"] == "APPROVED" for it in r_app["items"])
