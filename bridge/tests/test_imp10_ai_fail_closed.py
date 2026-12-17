"""
IMP-10 Regression Suite: Fail-closed AI provider client, real usage accounting,
and honest KPI token/cost completeness (strictly offline with mocked HTTP).
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

import app.ai.client as ai_client_mod
from app.ai.client import StatelessAIOrchestrator, parse_dify_workflow_envelope
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.kpi import compute_business_kpi_report, summarize_ai_token_usage, system_token_usage
from app.core.models import (
    AuditLog,
    Conversation,
    DiscoveredPostStatus,
    HandoffState,
    SyncState,
    Task,
    utcnow,
)
from app.transport import FacebookGroupPipeline


def _valid_selector_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "intent": "BUY_LAPTOP",
        "lead_score": 88,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_general",
        "outro_template_id": "s1_outro_battery_untested",
        "customer_budget_vnd": None,
        "need_handoff": False,
        "handoff_reason": None,
    }
    payload.update(overrides)
    return payload


def _valid_selector_json(**overrides: Any) -> str:
    return json.dumps(_valid_selector_payload(**overrides), ensure_ascii=False)


def _openai_ok_response(
    content: Any,
    *,
    usage: Any = None,
    run_id: str = "chatcmpl_test_1",
) -> httpx.Response:
    body: dict[str, Any] = {
        "id": run_id,
        "choices": [{"message": {"content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


@pytest.mark.parametrize(
    "failure_kind",
    [
        "http_503",
        "timeout",
        "invalid_json",
        "top_level_null",
        "top_level_list",
        "empty_choices",
        "bad_content_type",
        "bad_content_json",
        "bad_content_array",
        "schema_bad_score",
        "schema_free_text",
        "domain_unknown_sku",
        "domain_wrong_slot_template",
    ],
)
def test_direct_9router_both_models_fail_closed_no_heuristic_no_task(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
):
    secret_key = "sk_live_must_not_leak_in_audit"
    customer_text = "Cần tìm laptop tầm 10tr học kế toán SĐT 0912345678"
    monkeypatch.setattr(settings, "ninerouter_api_key", secret_key)

    called_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        req_body = json.loads(request.content.decode("utf-8"))
        called_models.append(req_body["model"])
        if failure_kind == "http_503":
            return httpx.Response(503, text="SENSITIVE_UPSTREAM_BODY_503")
        if failure_kind == "timeout":
            raise httpx.ReadTimeout("upstream timeout")
        if failure_kind == "invalid_json":
            return httpx.Response(200, content=b"{not-json-body")
        if failure_kind == "top_level_null":
            return httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"})
        if failure_kind == "top_level_list":
            return httpx.Response(200, json=["unexpected_list"])
        if failure_kind == "empty_choices":
            return httpx.Response(200, json={"id": "r1", "choices": []})
        if failure_kind == "bad_content_type":
            return _openai_ok_response(12345)
        if failure_kind == "bad_content_json":
            return _openai_ok_response("not valid json {")
        if failure_kind == "bad_content_array":
            return _openai_ok_response("[1, 2, 3]")
        if failure_kind == "schema_bad_score":
            return _openai_ok_response(_valid_selector_json(lead_score="high"))
        if failure_kind == "schema_free_text":
            return _openai_ok_response(_valid_selector_json(free_text="bao đổi trả vô điều kiện"))
        if failure_kind == "domain_unknown_sku":
            return _openai_ok_response(_valid_selector_json(recommended_skus=["CL-UNKNOWN-999"]))
        return _openai_ok_response(_valid_selector_json(intro_template_id="s1_outro_battery_untested"))

    orch = StatelessAIOrchestrator(
        mode="direct_9router",
        http_transport=httpx.MockTransport(handler),
    )

    def _forbid_heuristic(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("run_deterministic_selector must NEVER run after provider errors")

    monkeypatch.setattr(orch, "run_deterministic_selector", _forbid_heuristic)

    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture, ai_orchestrator=orch)
    post, task = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id=f"P_FAIL_{failure_kind}",
        author_id="buyer_fail_1",
        author_name="Khách Fail",
        content_text=customer_text,
    )

    assert called_models == [settings.ninerouter_select_model, settings.ninerouter_fallback_model]
    assert task is None
    assert post.status == DiscoveredPostStatus.SKIPPED.value
    assert db_session.query(Task).count() == 0

    audit = db_session.query(AuditLog).filter(AuditLog.action == "WORKFLOW_COMMENT").one()
    assert audit.result.startswith("FAILED:")
    assert audit.tokens_in is None
    assert audit.tokens_out is None
    assert audit.details_json is not None
    assert secret_key not in audit.details_json
    assert "0912345678" not in audit.details_json
    assert "học kế toán" not in audit.details_json
    assert "SENSITIVE_UPSTREAM_BODY_503" not in audit.details_json

    details = json.loads(audit.details_json)
    assert details["provider_mode"] == "direct_9router"
    assert details["usage_status"] == "unknown"
    assert details["usage_complete"] is False
    assert details["missing_usage_attempts"] == 2
    assert len(details["attempts"]) == 2
    assert [a["model"] for a in details["attempts"]] == called_models


@pytest.mark.parametrize(
    ("primary_content", "primary_usage", "expect_complete", "expect_status", "expect_in", "expect_out"),
    [
        ("{broken_json_from_primary", None, False, "unknown", 210, 65),
        ("{broken_json_from_primary", {"prompt_tokens": 80, "completion_tokens": 20}, True, "known", 290, 85),
        (_valid_selector_json(lead_score="high"), {"prompt_tokens": 70, "completion_tokens": 15}, True, "known", 280, 80),
        (_valid_selector_json(recommended_skus=["CL-UNKNOWN-999"]), None, False, "unknown", 210, 65),
    ],
)
def test_direct_9router_primary_malformed_then_fallback_succeeds_and_usage_accounting(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    primary_content: str,
    primary_usage: dict[str, Any] | None,
    expect_complete: bool,
    expect_status: str,
    expect_in: int,
    expect_out: int,
):
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        req_body = json.loads(request.content.decode("utf-8"))
        model = req_body["model"]
        seen_models.append(model)
        if len(seen_models) == 1:
            return _openai_ok_response(primary_content, usage=primary_usage, run_id="r_pri")
        return _openai_ok_response(
            _valid_selector_json(),
            usage={"prompt_tokens": 210, "completion_tokens": 65},
            run_id="r_fb_ok",
        )

    orch = StatelessAIOrchestrator(
        mode="direct_9router",
        http_transport=httpx.MockTransport(handler),
    )
    ok, parsed, info = orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_FALLBACK_1",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán tầm 10tr",
        catalog_adapter=catalog_fixture,
    )

    assert ok is True
    assert parsed is not None and parsed["recommended_skus"] == ["CL-DL-5420-01"]
    assert info == "r_fb_ok"
    assert seen_models == [settings.ninerouter_select_model, settings.ninerouter_fallback_model]

    audit = db_session.query(AuditLog).filter(AuditLog.action == "WORKFLOW_COMMENT").one()
    assert audit.result == "SUCCEEDED"
    expected_col_in = expect_in if expect_complete else None
    expected_col_out = expect_out if expect_complete else None
    assert audit.tokens_in == expected_col_in
    assert audit.tokens_out == expected_col_out
    details = json.loads(audit.details_json or "{}")
    assert details["usage_status"] == expect_status
    assert details["usage_complete"] is expect_complete
    assert details["tokens_in"] == expected_col_in
    assert details["tokens_out"] == expected_col_out
    assert details["known_tokens_in"] == expect_in
    assert details["known_tokens_out"] == expect_out
    assert details["model"] == settings.ninerouter_fallback_model
    assert len(details["attempts"]) == 2
    assert details["attempts"][0]["status"] != "succeeded"
    assert details["attempts"][1]["status"] == "succeeded"

    kpi = compute_business_kpi_report(db_session)
    assert kpi.tokens_in_total == expect_in
    assert kpi.tokens_out_total == expect_out
    assert kpi.ai_usage_complete is expect_complete
    assert (kpi.estimated_ai_cost_vnd is not None) is expect_complete


def test_direct_9router_uses_configured_ai_timeout_seconds(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
):
    assert settings.ai_timeout_seconds == 25.0
    observed_timeouts: list[Any] = []
    real_client_cls = httpx.Client
    mock_transport = httpx.MockTransport(
        lambda _req: _openai_ok_response(
            _valid_selector_json(),
            usage={"prompt_tokens": 100, "completion_tokens": 25},
        )
    )

    def _recording_client(*args: Any, **kwargs: Any) -> httpx.Client:
        observed_timeouts.append(kwargs.get("timeout"))
        kwargs["transport"] = mock_transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(ai_client_mod.httpx, "Client", _recording_client)
    monkeypatch.setattr(settings, "ai_timeout_seconds", 19.5)

    orch = StatelessAIOrchestrator(mode="direct_9router")
    ok, _parsed, _info = orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_TIMEOUT_CFG",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán tầm 10tr",
        catalog_adapter=catalog_fixture,
    )
    assert ok is True
    assert observed_timeouts == [19.5]


@pytest.mark.parametrize("bad_mode", ["unknown_mode", "", "   ", "openai"])
def test_unknown_mode_fails_closed_without_http_or_heuristic(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
    bad_mode: str,
):
    orch = StatelessAIOrchestrator(mode=bad_mode)

    def _forbid_heuristic(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("heuristic must not run for unknown mode")

    monkeypatch.setattr(orch, "run_deterministic_selector", _forbid_heuristic)

    ok, parsed, info = orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_BAD_MODE",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán",
        catalog_adapter=catalog_fixture,
    )
    assert ok is False
    assert parsed is None
    assert info.startswith("UNSUPPORTED_AI_PROVIDER_MODE:")

    audit = db_session.query(AuditLog).filter(AuditLog.action == "WORKFLOW_COMMENT").one()
    assert audit.tokens_in == 0
    assert audit.tokens_out == 0
    details = json.loads(audit.details_json or "{}")
    assert details["usage_status"] == "non_billable"
    assert details["attempts"] == []


@pytest.mark.parametrize(
    ("raw_payload", "expected_prefix"),
    [
        (None, "DIFY_INVALID_ENVELOPE"),
        ([1, 2, 3], "DIFY_INVALID_ENVELOPE"),
        ("plain_string", "DIFY_INVALID_ENVELOPE"),
        (42, "DIFY_INVALID_ENVELOPE"),
        ({"data": None}, "DIFY_MISSING_DATA_ENVELOPE"),
        ({"data": {"status": "failed", "error": "upstream err"}}, "DIFY_WORKFLOW_FAILED"),
        ({"data": {"status": "succeeded", "outputs": {"result_json": "null"}}}, "DIFY_RESULT_NOT_OBJECT"),
        ({"data": {"status": "succeeded", "outputs": {"result_json": "[1]"}}}, "DIFY_RESULT_NOT_OBJECT"),
    ],
)
def test_parse_dify_workflow_envelope_fails_closed_without_crashing(
    raw_payload: Any,
    expected_prefix: str,
):
    ok, parsed, info = parse_dify_workflow_envelope(200, raw_payload)
    assert ok is False
    assert parsed is None
    assert info.startswith(expected_prefix)


def _dify_body(
    run_id: str,
    *,
    status: str = "succeeded",
    result_json: str | None = None,
    usage: dict[str, Any] | None = None,
    error: str | None = None,
) -> bytes:
    payload: dict[str, Any] = {
        "workflow_run_id": run_id,
        "data": {
            "status": status,
            "outputs": {} if result_json is None else {"result_json": result_json},
        },
    }
    if error is not None:
        payload["data"]["error"] = error
    if usage is not None:
        payload["metadata"] = {"usage": usage}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize(
    ("raw_body", "expect_ok", "expect_usage_status", "expect_in", "expect_out"),
    [
        (b"null", False, "unknown", None, None),
        (b'["bad_top_level"]', False, "unknown", None, None),
        (_dify_body("wfr_fail_200", status="failed", error="SECRET_CUSTOMER_PROMPT_LEAK_0912345678"), False, "unknown", None, None),
        (_dify_body("wfr_dify_known", result_json=_valid_selector_json(), usage={"prompt_tokens": 320, "completion_tokens": 85}), True, "known", 320, 85),
        (_dify_body("wfr_dify_total_only", result_json=_valid_selector_json(), usage={"total_tokens": 405}), True, "unknown", None, None),
        (_dify_body("wfr_dify_bad_schema", result_json=_valid_selector_json(intent="SPAM"), usage={"prompt_tokens": 140, "completion_tokens": 35}), False, "known", 140, 35),
        (_dify_body("wfr_dify_unknown_sku", result_json=_valid_selector_json(recommended_skus=["CL-NOPE-01"]), usage={"prompt_tokens": 110, "completion_tokens": 30}), False, "known", 110, 30),
        (_dify_body("wfr_dify_bad_tpl", result_json=_valid_selector_json(outro_template_id="s1_intro_general"), usage={"prompt_tokens": 90, "completion_tokens": 25}), False, "known", 90, 25),
    ],
)
def test_dify_workflow_envelopes_and_usage_accounting(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    raw_body: bytes,
    expect_ok: bool,
    expect_usage_status: str,
    expect_in: int | None,
    expect_out: int | None,
):
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, content=raw_body, headers={"Content-Type": "application/json"})
    )
    orch = StatelessAIOrchestrator(mode="dify_workflow", http_transport=transport)
    ok, parsed, _info = orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_DIFY_1",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán",
        catalog_adapter=catalog_fixture,
    )
    assert ok is expect_ok
    assert (parsed is not None) is expect_ok

    audit = db_session.query(AuditLog).filter(AuditLog.action == "WORKFLOW_COMMENT").one()
    assert audit.tokens_in == expect_in
    assert audit.tokens_out == expect_out
    assert "SECRET_CUSTOMER_PROMPT_LEAK_0912345678" not in (audit.details_json or "")
    assert "SECRET_CUSTOMER_PROMPT_LEAK_0912345678" not in audit.result
    details = json.loads(audit.details_json or "{}")
    assert details["usage_status"] == expect_usage_status


@pytest.mark.parametrize(
    ("usage_payload", "expect_status", "expect_in", "expect_out"),
    [
        ({"prompt_tokens": True, "completion_tokens": 10}, "unknown", None, None),
        ({"prompt_tokens": 10, "completion_tokens": False}, "unknown", None, None),
        ({"prompt_tokens": -1, "completion_tokens": 10}, "unknown", None, None),
        ({"total_tokens": 500}, "unknown", None, None),
        ({}, "unknown", None, None),
        ({"prompt_tokens": 0, "completion_tokens": 0}, "known", 0, 0),
    ],
)
def test_9router_usage_validation_rejects_bool_negative_and_total_only(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    usage_payload: dict[str, Any],
    expect_status: str,
    expect_in: int | None,
    expect_out: int | None,
):
    transport = httpx.MockTransport(
        lambda _req: _openai_ok_response(_valid_selector_json(), usage=usage_payload)
    )
    orch = StatelessAIOrchestrator(mode="direct_9router", http_transport=transport)
    ok, _parsed, _info = orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_USAGE_VAL",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán",
        catalog_adapter=catalog_fixture,
    )
    assert ok is True
    audit = db_session.query(AuditLog).filter(AuditLog.action == "WORKFLOW_COMMENT").one()
    assert audit.tokens_in == expect_in
    assert audit.tokens_out == expect_out
    details = json.loads(audit.details_json or "{}")
    assert details["usage_status"] == expect_status


def test_offline_heuristic_records_non_billable_zero_tokens_and_kpi_unknown_cost(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
):
    # Non-AI operational audit logs (default tokens_in=None/tokens_out=None, details_json=None)
    # must NEVER be counted as missing AI usage.
    non_ai_stop = AuditLog(actor="admin_ui", action="SET_STOP_ALL", result="SUCCEEDED", created_at=utcnow())
    non_ai_takeover = AuditLog(
        actor="admin_ui", action="COMMIT_TAKEOVER", result="SUCCEEDED", created_at=utcnow()
    )
    db_session.add_all(
        [
            non_ai_stop,
            non_ai_takeover,
            Conversation(
                id="conv_kpi_1",
                channel_type="PERSONAL",
                account_id="acc_sale_1",
                external_thread_id="th_kpi_1",
                source_tag="src:group:grp_sv",
                handoff_state=HandoffState.HUMAN_ACTIVE.value,
                sync_state=SyncState.READY.value,
            ),
        ]
    )
    db_session.commit()
    assert non_ai_stop.tokens_in is None and non_ai_stop.tokens_out is None
    assert non_ai_takeover.tokens_in is None and non_ai_takeover.tokens_out is None

    # 1. Explicit offline heuristic_fallback -> non-billable, 0 tokens (no fabricated 800/1500/150/300)
    heuristic_orch = StatelessAIOrchestrator(mode="heuristic_fallback")
    ok_h, parsed_h, _ = heuristic_orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_OFFLINE",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán tầm 10tr",
        catalog_adapter=catalog_fixture,
    )
    assert ok_h is True and parsed_h is not None
    h_audit = db_session.query(AuditLog).filter(AuditLog.action == "WORKFLOW_COMMENT").one()
    assert h_audit.tokens_in == 0
    assert h_audit.tokens_out == 0
    h_details = json.loads(h_audit.details_json or "{}")
    assert h_details["offline"] is True
    assert h_details["billable"] is False
    assert h_details["usage_status"] == "non_billable"

    rep_offline = compute_business_kpi_report(db_session)
    assert rep_offline.tokens_in_total == 0
    assert rep_offline.tokens_out_total == 0
    assert rep_offline.ai_usage_missing_count == 0
    assert rep_offline.ai_usage_non_billable_count == 1
    assert rep_offline.ai_usage_complete is True
    assert rep_offline.estimated_ai_cost_vnd == 0

    # 2. Known real provider usage -> exact known totals + reference estimate cost
    known_orch = StatelessAIOrchestrator(
        mode="direct_9router",
        http_transport=httpx.MockTransport(
            lambda _req: _openai_ok_response(
                _valid_selector_json(),
                usage={"prompt_tokens": 1_000_000, "completion_tokens": 500_000},
            )
        ),
    )
    ok_k, _, _ = known_orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_KNOWN_COST",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán tầm 10tr",
        catalog_adapter=catalog_fixture,
    )
    assert ok_k is True

    rep_known = compute_business_kpi_report(db_session)
    assert rep_known.tokens_in_total == 1_000_000
    assert rep_known.tokens_out_total == 500_000
    assert rep_known.ai_usage_known_count == 1
    assert rep_known.ai_usage_missing_count == 0
    assert rep_known.ai_usage_complete is True
    assert rep_known.estimated_ai_cost_vnd == 22950
    assert rep_known.cost_per_qualified_lead_vnd == 22950
    assert rep_known.ai_cost_is_reference_estimate is True

    # 3. Add a WORKFLOW_* run with missing/unknown usage -> KPI must NOT claim complete cost
    unknown_orch = StatelessAIOrchestrator(
        mode="direct_9router",
        http_transport=httpx.MockTransport(
            lambda _req: _openai_ok_response(_valid_selector_json(), usage={"total_tokens": 999})
        ),
    )
    ok_u, _, _ = unknown_orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="P_UNKNOWN_COST",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần tìm laptop học kế toán tầm 10tr",
        catalog_adapter=catalog_fixture,
    )
    assert ok_u is True
    u_audit = (
        db_session.query(AuditLog)
        .filter(AuditLog.action == "WORKFLOW_COMMENT")
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert u_audit is not None
    assert u_audit.tokens_in is None
    assert u_audit.tokens_out is None

    rep_unknown = compute_business_kpi_report(db_session)
    assert rep_unknown.tokens_in_total == 1_000_000
    assert rep_unknown.tokens_out_total == 500_000
    assert rep_unknown.ai_usage_known_count == 1
    assert rep_unknown.ai_usage_missing_count == 1
    assert rep_unknown.ai_usage_complete is False
    assert rep_unknown.estimated_ai_cost_vnd is None
    assert rep_unknown.cost_per_qualified_lead_vnd is None

    summary = summarize_ai_token_usage(db_session.query(AuditLog).all())
    assert summary.workflow_runs_total == 3
    assert summary.missing_usage_count == 1
    db_session.add_all(AuditLog(actor="test", action="EVENT", result="ok") for _ in range(40))
    db_session.commit()
    assert system_token_usage(db_session) == summary
