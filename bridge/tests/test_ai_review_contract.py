"""Provider output must satisfy schema before pipeline consumes it."""
import json

import pytest

from app.ai.client import parse_dify_workflow_envelope


@pytest.mark.parametrize(
    "change",
    [
        {"lead_score": "high"},
        {"lead_score": True},
        {"lead_score": 101},
        {"lead_score": -1},
        {"need_handoff": "false"},
        {"recommended_skus": "CL-DL-5420-01"},
        {"customer_budget_vnd": True},
        {"handoff_reason": []},
    ],
)
def test_provider_result_rejects_wrong_field_types(change):
    result = {
        "intent": "BUY_LAPTOP",
        "lead_score": 88,
        "recommended_skus": ["CL-DL-5420-01"],
        "intro_template_id": "s1_intro_budget_match",
        "outro_template_id": "s1_outro_battery_untested",
        "customer_budget_vnd": 12000000,
        "need_handoff": False,
        "handoff_reason": None,
    }
    result.update(change)
    envelope = {
        "workflow_run_id": "review-contract",
        "data": {"status": "succeeded", "outputs": {"result_json": json.dumps(result)}},
    }
    ok, parsed, reason = parse_dify_workflow_envelope(200, envelope)
    assert not ok, reason
    assert parsed is None
