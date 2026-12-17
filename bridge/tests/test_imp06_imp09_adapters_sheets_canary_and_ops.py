r"""
IMP-06 & IMP-09 Offline Verification Suite:
1. IMP-06/S1: CatalogAdapter Google Sheets read-only mode (`source_mode="google_sheets"`) + fail-closed
   (never falls back to sample CSV on missing spreadsheet_id, missing/invalid service_account.json,
   HTTP error, or malformed columns) + mocked Google Sheets v4 API response.
2. IMP-06/S3: Canary health check honesty (`CANARY_UNVERIFIED_NOT_RUN` when no live DOM/page observation,
   `CANARY_OK` / `CANARY_SELECTOR_BROKEN` when probing a local page fixture) + observed timestamp post-age
   calculation (`compute_post_age_hours`, no fake `0.2h` freshness assumption when timestamp is missing).
3. IMP-06/S3–S5: GroupPlaywrightDriver local browser page fixture loop (`scan_page_slice`,
   `scan_and_process_group_page`, `execute_group_comment_task`), PersonalMessengerAdapter &
   MessengerAIConsultant removal of `or 1001` fallback Chatwoot conversation ID routing, Tier N2
   `execute_outbound_messenger_task`, and MetaPagesPublisher `execute_page_post_task`.
4. IMP-09/S0 & S6: `.gitignore` blocks runtime DB and backup dumps, `infra/init-db.sql` uses `\getenv`
   instead of hardcoded passwords, `infra/backup/manage_ops.ps1` enforces `$LASTEXITCODE`, atomic `.tmp`
   backup rename, worker stop before restore, `ON_ERROR_STOP=1`, and `--database-url` post-restore quarantine.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

import app.cli as cli_mod
from app.catalog.adapter import (
    CatalogAdapter,
    parse_google_sheets_values_payload,
    validate_google_service_account_file,
)
from app.core.engine import acquire_account_lock, is_stop_all_enabled, lease_next_task
from app.core.kpi import MessengerAIConsultant
from app.core.models import (
    Account,
    AuditLog,
    Conversation,
    DiscoveredPostStatus,
    GroupMode,
    HandoffState,
    MessengerMode,
    PublishPlanStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
)
from app.supervisor import SELECTOR_REGISTRY_V1, PlaywrightSupervisor
from app.transport import FacebookGroupPipeline, MetaPagesPublisher
from app.transport.chatwoot import ChatwootClient
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
    compute_post_age_hours,
)


class _FakeInputBox:
    def __init__(self, page: _FakePlaywrightPage, *, fail_on_press: bool = False):
        self._page = page
        self._fail_on_press = fail_on_press
        self._buffered = ""

    def fill(self, text: str) -> None:
        self._buffered = text

    def press(self, key: str) -> None:
        if self._fail_on_press:
            raise RuntimeError("DOM_DETACHED_DURING_ENTER")
        if key == "Enter" and self._page.echo_submitted_text:
            self._page.body_text += f"\n{self._buffered}"


class _FakePlaywrightResponse:
    def __init__(self, url: str, body: str):
        self.url = url
        self._body = body

    def text(self) -> str:
        return self._body


class _FakePlaywrightPage:
    """Offline local browser Page fixture for GroupPlaywrightDriver & PersonalMessengerAdapter."""

    def comment_receipts(self, pid: str, text: str) -> dict[str, object]:
        return {"ids": ["827362901"] if text in self.body_text else [], "pending": False}

    def __init__(
        self,
        *,
        url: str = "https://www.facebook.com/groups/fb_grp_1001",
        body_text: str = "Chợ Laptop Sinh Viên",
        present_selectors: set[str] | None = None,
        graphql_responses: list[tuple[str, str]] | None = None,
        dom_articles: list[dict[str, Any]] | None = None,
        echo_submitted_text: bool = True,
        fail_on_press: bool = False,
    ):
        self.url = url
        self.body_text = body_text
        self.present_selectors = (
            present_selectors
            if present_selectors is not None
            else {
                SELECTOR_REGISTRY_V1["facebook_group"]["feed_article"],
                SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"],
                SELECTOR_REGISTRY_V1["messenger_personal"]["message_input"],
            }
        )
        self._graphql_responses = list(graphql_responses or [])
        self._dom_articles = list(dom_articles or [])
        self._listeners: dict[str, list[Any]] = {}
        self.echo_submitted_text = echo_submitted_text
        self.fail_on_press = fail_on_press
        self.scroll_calls = 0

    def on(self, event_name: str, callback: Any) -> None:
        self._listeners.setdefault(event_name, []).append(callback)

    def goto(self, target_url: str) -> None:
        self.url = target_url
        for r_url, r_body in self._graphql_responses:
            resp = _FakePlaywrightResponse(r_url, r_body)
            for cb in self._listeners.get("response", []):
                cb(resp)

    def inner_text(self, selector: str) -> str:
        return self.body_text

    def evaluate(self, script: str) -> None:
        self.scroll_calls += 1

    def query_selector(self, selector: str) -> Any:
        if selector not in self.present_selectors:
            return None
        if selector in (
            SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"],
            SELECTOR_REGISTRY_V1["messenger_personal"]["message_input"],
        ):
            return _FakeInputBox(self, fail_on_press=self.fail_on_press)
        return {"selector": selector}

    def query_selector_all(self, selector: str) -> list[Any]:
        if selector == SELECTOR_REGISTRY_V1["facebook_group"]["feed_article"]:
            return list(self._dom_articles)
        return []


def test_imp06_s1_google_sheets_readonly_adapter_and_fail_closed_no_csv_fallback(
    tmp_path: Path,
):
    sa_path = tmp_path / "service_account.json"
    sa_path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": "citilap-reader@citilap-auto.iam.gserviceaccount.com",
                "private_key": "-----BEGIN PRIVATE KEY-----\nMIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC\n-----END PRIVATE KEY-----\n",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    sa_info = validate_google_service_account_file(sa_path)
    assert sa_info["scope"] == "https://www.googleapis.com/auth/spreadsheets.readonly"

    # 1. Fail closed when source_mode="google_sheets" and spreadsheet_id / credentials / HTTP fail;
    # MUST NEVER fall back to sample_catalog.csv even though csv_path exists!
    missing_id_adapter = CatalogAdapter(
        source_mode="google_sheets",
        spreadsheet_id="",
        service_account_json_path=sa_path,
    )
    with pytest.raises(ValueError, match="spreadsheet_id"):
        missing_id_adapter.get_snapshot()
    assert missing_id_adapter.is_stale() is True
    assert missing_id_adapter.get_sellable_items() == []

    missing_sa_adapter = CatalogAdapter(
        source_mode="google_sheets",
        spreadsheet_id="sheet_12345",
        service_account_json_path=tmp_path / "nonexistent_sa.json",
    )
    with pytest.raises(FileNotFoundError, match="service account JSON not found"):
        missing_sa_adapter.get_snapshot()
    assert missing_sa_adapter.is_stale() is True

    # Unknown source_mode (including legacy ambiguous "csv_or_sheets") must fail closed
    bad_mode_adapter = CatalogAdapter(source_mode="csv_or_sheets")
    with pytest.raises(ValueError, match="Unsupported catalog_source_mode"):
        bad_mode_adapter.get_snapshot()
    assert bad_mode_adapter.is_stale() is True

    # 2. Mocked Google Sheets API v4 values response via httpx.MockTransport
    sheets_api_payload = {
        "range": "Catalog!A1:I3",
        "majorDimension": "ROWS",
        "values": [
            [
                "sku",
                "model_name",
                "specs_summary",
                "price_vnd",
                "status",
                "image_urls",
                "warranty_note",
                "battery_test",
                "source_updated_at",
            ],
            [
                "CL-SH-5420-01",
                "Dell Latitude 5420 (Sheets)",
                "i5-1135G7 / RAM 16GB / SSD 256GB / 14 FHD",
                "10800000",
                "CON_HANG",
                "https://drive.google.com/file/d/1SheetImgAbc/view",
                "BH 6 tháng CitiLap",
                "Pin 88% (test 4h)",
                "2026-11-21T10:00:00+07:00",
            ],
            [
                "CL-SH-9999-02",
                "ThinkPad T14s Gen 2 (Sheets)",
                "i7-1165G7 / RAM 16GB / SSD 512GB",
                "13900000",
                "HET_HANG",
                "",
                "BH 6 tháng CitiLap",
                "",
                "2026-11-21T10:00:00+07:00",
            ],
        ],
    }

    captured_requests: list[httpx.Request] = []

    def _mock_sheets_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        if request.headers.get("Authorization") != "Bearer ya29.mock_readonly_token":
            return httpx.Response(403, json={"error": {"message": "Forbidden"}})
        return httpx.Response(200, json=sheets_api_payload)

    mock_http_client = httpx.Client(transport=httpx.MockTransport(_mock_sheets_handler))
    sheets_adapter = CatalogAdapter(
        source_mode="google_sheets",
        spreadsheet_id="1AbCdEfGhIjKlMnOpQrStUvWxYz",
        sheets_range="Catalog!A1:I500",
        service_account_json_path=sa_path,
        sheets_http_client=mock_http_client,
        sheets_access_token="ya29.mock_readonly_token",
    )
    snap = sheets_adapter.get_snapshot()
    assert len(captured_requests) == 1
    assert "sheets.googleapis.com/v4/spreadsheets/1AbCdEfGhIjKlMnOpQrStUvWxYz/values/" in str(
        captured_requests[0].url
    )
    assert sheets_adapter.is_stale() is False
    assert "CL-SH-5420-01" in snap.items_by_sku
    sellable = sheets_adapter.get_sellable_items()
    assert [it.sku for it in sellable] == ["CL-SH-5420-01"]
    assert sellable[0].price_vnd == 10800000

    # 3. Subsequent Google Sheets HTTP failure marks adapter stale even within 30m cache window
    bad_token_client = httpx.Client(transport=httpx.MockTransport(_mock_sheets_handler))
    sheets_adapter.sheets_http_client = bad_token_client
    sheets_adapter.sheets_access_token = "expired_token"
    sheets_adapter.prepare_snapshot(force_refresh=True)
    assert sheets_adapter.is_stale() is True
    ok_pre, reason_pre = sheets_adapter.verify_pre_send(
        referenced_skus=["CL-SH-5420-01"],
        original_snapshot_map={"CL-SH-5420-01": sellable[0].commercial_fingerprint()},
        allow_refresh=False,
    )
    assert ok_pre is False
    assert reason_pre is not None and "BLOCKED_CATALOG_STALE:refresh_failed" in reason_pre

    # 4. Malformed Sheets header missing required columns fails closed
    with pytest.raises(ValueError, match="missing required columns"):
        parse_google_sheets_values_payload({"values": [["sku", "model_name"], ["A", "B"]]})


def test_imp06_s3_canary_unverified_without_dom_and_observed_timestamp_age(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    sup = PlaywrightSupervisor()

    # 1. Calling run_canary_selector_check with no page and no observed selectors MUST report UNVERIFIED/NOT_RUN
    ok_unverified, msg_unverified = sup.run_canary_selector_check(db_session)
    assert ok_unverified is False
    assert msg_unverified == "CANARY_UNVERIFIED_NOT_RUN"
    last_log = (
        db_session.query(AuditLog)
        .filter(AuditLog.action == "CANARY_CHECK")
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert last_log is not None and last_log.result == "UNVERIFIED"

    # 2. Probing a local page fixture with all required selectors present -> CANARY_OK
    good_page = _FakePlaywrightPage()
    ok_good, msg_good = sup.run_canary_selector_check(db_session, page=good_page)
    assert ok_good is True
    assert msg_good == "CANARY_OK"

    # 3. Probing a local page fixture missing comment_box -> CANARY_SELECTOR_BROKEN
    broken_page = _FakePlaywrightPage(
        present_selectors={SELECTOR_REGISTRY_V1["facebook_group"]["feed_article"]}
    )
    ok_broken, msg_broken = sup.run_canary_selector_check(db_session, page=broken_page)
    assert ok_broken is False
    assert "CANARY_SELECTOR_BROKEN" in msg_broken

    # 4. compute_post_age_hours returns None when timestamp is missing/invalid, and exact age when present
    assert compute_post_age_hours(None) is None
    assert compute_post_age_hours(True) is None
    assert compute_post_age_hours(0) is None
    assert compute_post_age_hours(1700000000, now_epoch=1700036000) == pytest.approx(10.0)

    # 5. Unknown timestamp (created_timestamp=None) with > 15 existing comments is NOT treated as 0.2h fresh
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    dp_unknown_hot, task_unknown_hot = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="P_UNKNOWN_AGE_HOT",
        author_id="u_hot_1",
        author_name="Khách Hot",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
        created_timestamp=None,
        existing_sales_comments_count=18,
    )
    assert dp_unknown_hot.status == DiscoveredPostStatus.SKIPPED.value
    assert task_unknown_hot is None


def test_imp06_s3_s5_playwright_page_loop_no_1001_fallback_and_meta_pages_dispatch(
    db_session: Session, catalog_fixture: CatalogAdapter
):
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.group_mode = GroupMode.AI_AUTO.value
    acc1.min_action_gap_seconds = 0
    db_session.commit()

    driver = GroupPlaywrightDriver(max_slice_seconds=15.0)
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)

    now_epoch = 1763720000.0
    fresh_ts = int(now_epoch - 1800)  # 0.5h old
    old_hot_ts = int(now_epoch - 36000)  # 10.0h old

    graphql_payload = "for (;;);" + json.dumps(
        {
            "data": {
                "group": {
                    "feed": {
                        "edges": [
                            {
                                "node": {
                                    "post_id": "91000001",
                                    "message": {
                                        "text": "Cần tìm laptop tầm 10tr học kế toán"
                                    },
                                    "actors": [{"id": "10005551", "name": "Nguyễn Hải"}],
                                    "creation_time": fresh_ts,
                                    "comment_count": 2,
                                }
                            },
                            {
                                "node": {
                                    "post_id": "91000002",
                                    "message": {"text": "Cần tìm laptop tầm 10tr học kế toán"},
                                    "actors": [{"id": "10005552", "name": "Trần Bình"}],
                                    "creation_time": old_hot_ts,
                                    "comment_count": 20,
                                }
                            },
                        ]
                    }
                }
            }
        },
        ensure_ascii=False,
    )
    page = _FakePlaywrightPage(
        graphql_responses=[("https://www.facebook.com/api/graphql/", graphql_payload)],
        dom_articles=[
            {
                "permalink_href": "https://www.facebook.com/groups/1001/posts/91000003",
                "author_href": "https://www.facebook.com/user/10005553",
                "author_name": "Lê Cường",
                "text": "Cần tìm laptop tầm 12tr văn phòng",
                "created_timestamp": None,
                "comments_count": 19,  # Unknown timestamp + > 15 comments -> must be skipped!
            }
        ],
    )

    scan_res = driver.scan_and_process_group_page(
        db_session,
        account_id="acc_sale_1",
        group_id="grp_sv",
        page=page,
        pipeline=pipeline,
        target_url="https://www.facebook.com/groups/fb_grp_1001",
        scroll_steps=2,
        now_epoch=now_epoch,
    )
    assert scan_res["ok"] is True
    assert page.scroll_calls == 2
    # Only post 91000001 (fresh 0.5h, 2 comments) should create a comment task;
    # 91000002 (10h old, 20 comments) and 91000003 (unknown age, 19 comments) must be skipped!
    assert len(scan_res["discovered_posts"]) == 3
    assert len(scan_res["created_task_ids"]) == 1
    cmt_task_id = scan_res["created_task_ids"][0]

    # Execute the leased GROUP_COMMENT task via GroupPlaywrightDriver on the local page fixture
    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_pw_1")
    assert lock is not None
    leased = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w_pw_1")
    assert leased is not None and leased.task_id == cmt_task_id

    ok_cmt, ext_cmt_id = driver.execute_group_comment_task(
        db_session,
        task_id=cmt_task_id,
        worker_id="w_pw_1",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=page,
        catalog_adapter=catalog_fixture,
    )
    assert ok_cmt is True
    assert ext_cmt_id == "827362901"
    from app.core.models import DiscoveredPost
    assert db_session.query(DiscoveredPost).filter_by(fb_post_id="91000001").one().external_comment_id == ext_cmt_id
    cmt_task = db_session.get(Task, cmt_task_id)
    assert cmt_task is not None and cmt_task.status == TaskStatus.SUCCEEDED.value

    # Verify PersonalMessengerAdapter & MessengerAIConsultant NEVER fall back to Chatwoot conversation 1001
    cw_client = ChatwootClient(dry_run=True)
    pm_adapter = PersonalMessengerAdapter(
        tier=PersonalMessengerTier.N2_TWO_WAY_REPLY,
        chatwoot_client=cw_client,
    )
    res_unmapped = pm_adapter.handle_observed_dom_message(
        db_session,
        account_id="acc_sale_1",
        external_thread_id="th_unmapped_99",
        external_msg_id="m_unmapped_1",
        content_text="Mình muốn hỏi máy Dell 5420",
    )
    assert res_unmapped["status"] == "INGESTED_INBOUND"
    assert res_unmapped["chatwoot_synced"] is False
    assert (
        res_unmapped["chatwoot_sync_reason"]
        == "MISSING_CHATWOOT_CONVERSATION_MAPPING_MANUAL_HANDLING"
    )
    # Zero messages sent to conversation 1001!
    assert len(cw_client.history) == 0

    # MessengerAIConsultant in AI_DRAFT mode with chatwoot_conversation_id=None must fail closed to WAITING_HUMAN
    acc1.messenger_mode = MessengerMode.AI_DRAFT.value
    conv_unmapped = db_session.get(Conversation, res_unmapped["conversation_id"])
    assert conv_unmapped is not None and conv_unmapped.chatwoot_conversation_id is None
    conv_unmapped.handoff_state = HandoffState.AI_DRAFT.value
    db_session.commit()

    consultant = MessengerAIConsultant(
        catalog_adapter=catalog_fixture, chatwoot_client=cw_client
    )
    draft_res = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv_unmapped.id,
        customer_text="Tầm 11tr có máy Dell nào sẵn hàng không?",
    )
    assert (
        draft_res["action"] == "FAILED_MISSING_CHATWOOT_CONVERSATION_ID_MANUAL_HANDLING"
    )
    assert len(cw_client.history) == 0
    db_session.refresh(conv_unmapped)
    assert conv_unmapped.handoff_state == HandoffState.WAITING_HUMAN.value

    # MetaPagesPublisher.execute_page_post_task end-to-end with mocked Meta Graph API
    publisher = MetaPagesPublisher(page_id="citilap_page_99", access_token="meta_page_tok_123")
    plan, page_task = publisher.create_publish_plan(
        db_session,
        account_id="acc_fanpage",
        target_type="PAGE",
        target_id="citilap_page_99",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    lock_page = acquire_account_lock(db_session, account_id="acc_fanpage", worker_id="w_page_1")
    assert lock_page is not None
    leased_page = lease_next_task(db_session, account_id="acc_fanpage", worker_id="w_page_1")
    assert leased_page is not None and leased_page.task_id == page_task.id

    meta_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"id": "citilap_page_99_post_555"})
        )
    )
    ok_page, ext_page_id = publisher.execute_page_post_task(
        db_session,
        task_id=page_task.id,
        worker_id="w_page_1",
        task_lease_generation=leased_page.lease_generation,
        account_lock_generation=lock_page.lock_generation,
        catalog_adapter=catalog_fixture,
        http_client=meta_http,
    )
    assert ok_page is True
    assert ext_page_id == "citilap_page_99_post_555"
    db_session.refresh(plan)
    db_session.refresh(page_task)
    assert plan.status == PublishPlanStatus.APPROVED.value
    assert plan.external_post_id == "citilap_page_99_post_555"
    assert page_task.status == TaskStatus.SUCCEEDED.value


def test_imp09_gitignore_init_db_sql_and_backup_restore_script_contract(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[2]

    # 1. Verify .gitignore blocks runtime SQLite DBs and SQL backup dumps
    gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
    assert "bridge/citilap_bridge.db" in gitignore_text
    assert "data/backups/*.sql" in gitignore_text
    assert "*.db" in gitignore_text

    # 2. Verify infra/init-db.sql uses psql \getenv and ON_ERROR_STOP instead of hardcoded passwords
    init_sql_text = (repo_root / "infra" / "init-db.sql").read_text(encoding="utf-8")
    assert "\\set ON_ERROR_STOP on" in init_sql_text
    assert "\\getenv cw_pw CHATWOOT_DB_PASSWORD" in init_sql_text
    assert "\\getenv df_pw DIFY_DB_PASSWORD" in init_sql_text
    assert "\\getenv br_pw BRIDGE_DB_PASSWORD" in init_sql_text
    assert "chatwoot_secret_pw" not in init_sql_text
    assert "dify_secret_pw" not in init_sql_text
    assert "bridge_secret_pw" not in init_sql_text

    # 3. Verify infra/backup/manage_ops.ps1 checks $LASTEXITCODE, uses atomic .tmp file,
    # stops workers before restore, passes ON_ERROR_STOP=1, and passes --database-url to post-restore-quarantine
    ps1_text = (repo_root / "infra" / "backup" / "manage_ops.ps1").read_text(encoding="utf-8")
    assert "Assert-LastExitCode" in ps1_text
    assert "$LASTEXITCODE -ne 0" in ps1_text
    assert "$outFile.tmp" in ps1_text
    assert "Move-Item -LiteralPath $tmpFile -Destination $outFile" in ps1_text
    assert "Destination $outFile -Force" not in ps1_text
    assert ps1_text.index("Assert-CompleteDump $RestoreFile") < ps1_text.index("docker stop $container")
    assert ps1_text.index("Dump drops the restore role") < ps1_text.index("docker stop $container")
    assert "ON_ERROR_STOP=1" in ps1_text
    assert "post-restore-quarantine --set-stop-all --database-url $targetDbUrl" in ps1_text
    assert "docker stop $container" in ps1_text

    # 4. Verify CLI `post-restore-quarantine --database-url <target>` quarantines the specified target DB
    target_db_file = tmp_path / "restored_target.sqlite"
    target_url = f"sqlite:///{target_db_file}"
    assert cli_mod.main(["stop-all", "--disable", "--database-url", target_url]) == 0

    from app.db import make_engine
    from sqlalchemy.orm import sessionmaker

    eng = make_engine(target_url)
    Sess = sessionmaker(bind=eng, expire_on_commit=False)
    with Sess() as s:
        assert is_stop_all_enabled(s) is False
        s.add(
            Account(
                id="acc_restore_1",
                name="Restore Sale 1",
                persona_id="sale_1",
                channel_type="PERSONAL",
                group_mode="SHADOW",
                messenger_mode="HUMAN_ONLY",
                stop_flag=False,
                status="ACTIVE",
            )
        )
        s.flush()
        s.add(
            Task(
                id="tsk_pre_restore_1",
                account_id="acc_restore_1",
                origin=TaskOrigin.AI.value,
                type=TaskType.GROUP_COMMENT.value,
                status=TaskStatus.SENDING.value,
                idempotency_key="comment:pre_restore_1",
            )
        )
        s.commit()

    assert (
        cli_mod.main(
            [
                "post-restore-quarantine",
                "--set-stop-all",
                "--database-url",
                target_url,
            ]
        )
        == 0
    )

    with Sess() as s:
        assert is_stop_all_enabled(s) is True
        quarantined = s.get(Task, "tsk_pre_restore_1")
        assert quarantined is not None
        assert quarantined.status == TaskStatus.QUARANTINED_RESTORE.value
    eng.dispose()
