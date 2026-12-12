"""AI Director must respect an existing human takeover at real send boundary."""
from types import SimpleNamespace

import pytest

from app.autosale.ai_director import AISalesDirector
from app.connectors import meta_graph
from app.core.models import Account, AccountStatus, ChannelType, Conversation, HandoffState


def test_director_meta_reply_does_not_send_into_human_active_thread(db_session, catalog_fixture, monkeypatch):
    account = Account(id="ci02b-page-account", name="review", channel_type=ChannelType.FANPAGE.value,
                      status=AccountStatus.ACTIVE.value, stop_flag=False)
    db_session.add(account)
    db_session.flush()
    db_session.add(Conversation(id="ci02b-thread", account_id=account.id, channel_type=ChannelType.FANPAGE.value,
                                external_thread_id="meta_msg:ci02b-page:ci02b-customer",
                                handoff_state=HandoffState.HUMAN_ACTIVE.value))
    db_session.commit()
    connection = SimpleNamespace(id="ci02b-connection", account_id=account.id, external_id="ci02b-page",
                                 enabled=True, perm_level="full")
    monkeypatch.setattr(meta_graph, "_resolve_meta_page_conn", lambda *args: (connection, {"page_id": "ci02b-page"}, ""))
    calls = []

    def graph_send(*args, **kwargs):
        calls.append(args)
        return {"message_id": "must-not-have-sent", "recipient_id": "ci02b-customer"}

    monkeypatch.setattr(meta_graph, "_graph_post", graph_send)
    result = AISalesDirector(catalog_adapter=catalog_fixture).execute_tool(
        db_session, tool_name="meta_page_reply_or_post", autonomy_level="FULL_AUTO",
        arguments={"action": "reply_messenger", "page_ref": "ci02b-page", "target_id": "ci02b-customer", "message": "review fixture only"},
    )
    assert not calls, "AI Director sent while human Sale owns conversation"
    assert result.get("ok") is False


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("meta_page_reply_or_post", {"action": "reply_messenger", "page_ref": "p1", "target_id": "u1", "message": "Hi"}),
        ("meta_page_reply_or_post", {"action": "post", "page_ref": "p1", "message": "Promo"}),
        ("meta_page_reply_or_post", {"action": "reply_comment", "page_ref": "p1", "target_id": "c1", "message": "Hi"}),
        ("zalo_send_message_safe", {"thread_id": "t1", "message": "Hi"}),
        ("pancake_reply_safe", {"conversation_id": "conv1", "message": "Hi"}),
    ],
)
def test_director_blocks_all_raw_outbound_tools_without_reading_creds_or_sending(
    db_session, catalog_fixture, monkeypatch, tool_name, arguments
):
    from app.connectors import pancake_chat, zalo_mcp
    from app.core.models import Task

    touched = []
    monkeypatch.setattr(meta_graph, "_resolve_meta_page_conn", lambda *a, **kw: touched.append("meta_conn"))
    monkeypatch.setattr(meta_graph, "_graph_post", lambda *a, **kw: touched.append("meta_send"))
    monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *a, **kw: touched.append("zalo_conn"))
    monkeypatch.setattr(zalo_mcp.zalo_live_pool, "send_message_live", lambda **kw: touched.append("zalo_live"))
    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", lambda *a, **kw: touched.append("zalo_cli"))
    monkeypatch.setattr(pancake_chat, "_resolve_pancake_connection", lambda *a, **kw: touched.append("pk_conn"))
    monkeypatch.setattr(pancake_chat, "_pancake_request", lambda *a, **kw: touched.append("pk_send"))

    conv_before = db_session.query(Conversation).count()
    task_before = db_session.query(Task).count()

    res = AISalesDirector(catalog_adapter=catalog_fixture).execute_tool(
        db_session, tool_name=tool_name, autonomy_level="FULL_AUTO", arguments=arguments
    )
    assert res["ok"] is False
    assert res["delivery_status"] == "blocked"
    assert res["error"] == f"RAW_OUTBOUND_TOOL_BLOCKED:{tool_name}"
    assert res.get("recommended_workflow")
    assert not touched, f"Blocked raw tool unexpectedly touched connector/transport: {touched}"
    assert db_session.query(Conversation).count() == conv_before
    assert db_session.query(Task).count() == task_before


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("meta_page_reply_or_post", {"action": "reply_messenger", "target_id": "u1", "message": "Hi"}),
        ("zalo_send_message_safe", {"thread_id": "t1", "message": "Hi"}),
        ("pancake_reply_safe", {"conversation_id": "conv1", "message": "Hi"}),
    ],
)
def test_director_stop_all_blocks_raw_tools_with_stop_all_flag(
    db_session, catalog_fixture, tool_name, arguments
):
    from app.core.engine import set_stop_all

    set_stop_all(db_session, enabled=True, actor="test_ci02b_c1")
    res = AISalesDirector(catalog_adapter=catalog_fixture).execute_tool(
        db_session, tool_name=tool_name, autonomy_level="FULL_AUTO", arguments=arguments
    )
    assert res["ok"] is False
    assert res["blocked_by_stop_all"] is True
    assert res["delivery_status"] == "blocked"
    assert res["error"] == "STOP_ALL_ACTIVE"


def test_director_approve_and_cycle_never_fake_delivery_and_followup_queues_ai_task(
    db_session, catalog_fixture, monkeypatch
):
    import json
    from datetime import timedelta

    from app.core.models import (
        AIAgentDecision,
        FollowUpSchedule,
        MessengerMode,
        SyncState,
        Task,
        TaskOrigin,
        TaskStatus,
        TaskType,
        utcnow,
    )

    acc = Account(
        id="acc_meta_ci02b_c1",
        name="Meta Cycle",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
        stop_flag=False,
    )
    conv_ai = Conversation(
        id="conv_ci02b_c1_ai",
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:page_c1:psid_ai",
        customer_name="Khach AI",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
    )
    dec = AIAgentDecision(
        id="dec_ci02b_c1_1",
        cycle_id="cyc_ci02b_c1_prop",
        decision_type="PROPOSED_ACTION",
        tool_name="meta_page_reply_or_post",
        reasoning="proposed raw reply",
        payload_json=json.dumps({"action": "reply_messenger", "page_ref": "page_c1", "target_id": "psid_ai", "message": "Hi"}),
        execution_mode="ADVISORY",
        status="PROPOSED",
        created_at=utcnow(),
    )
    db_session.add_all([acc, conv_ai, dec])
    db_session.flush()
    fup = FollowUpSchedule(
        id="fup_ci02b_c1",
        conversation_id=conv_ai.id,
        account_id=acc.id,
        step_number=1,
        due_at=utcnow() - timedelta(minutes=5),
        status="SCHEDULED",
        recommended_skus_json='["CL-DL-5420-01"]',
    )
    db_session.add(fup)
    db_session.commit()

    calls = []
    monkeypatch.setattr(meta_graph, "_graph_post", lambda *a, **kw: calls.append(a))

    director = AISalesDirector(catalog_adapter=catalog_fixture)

    # 1. Owner approval of raw tool stays FAILED (blocked), never APPROVED/delivered
    app_res = director.approve_and_execute_decision(db_session, decision_id=dec.id)
    assert app_res["ok"] is False
    assert app_res["status"] == "FAILED"
    assert app_res["result"]["delivery_status"] == "blocked"

    # 2. Cycle audits blocked raw tool as FAILED, while guarded follow-up queues AI Task (QUEUED, not SENT)
    monkeypatch.setattr(
        director,
        "_plan_with_9router_llm",
        lambda **kw: [
            {
                "tool_name": "zalo_send_message_safe",
                "arguments": {"thread_id": "t1", "message": "Bypass"},
                "reasoning": "attempt raw zalo send",
            },
            {
                "tool_name": "schedule_or_run_followups",
                "arguments": {},
                "reasoning": "queue guarded AI followups",
            },
        ],
    )
    cyc = director.run_autonomous_cycle(db_session, autonomy_level="FULL_AUTO", goal="CI-02B-C1 audit")
    assert cyc["ok"] is True
    assert not calls, "Raw transport must never be invoked"

    dec_zalo = (
        db_session.query(AIAgentDecision)
        .filter(AIAgentDecision.cycle_id == cyc["cycle_id"], AIAgentDecision.tool_name == "zalo_send_message_safe")
        .one()
    )
    assert dec_zalo.status == "FAILED"

    tasks = db_session.query(Task).filter(Task.conversation_id == conv_ai.id).all()
    assert len(tasks) == 1
    assert tasks[0].origin == TaskOrigin.AI.value
    assert tasks[0].type == TaskType.MESSENGER_SEND.value
    assert tasks[0].status == TaskStatus.PENDING.value
    assert tasks[0].catalog_snapshot_json is not None
    assert db_session.query(Task).filter(Task.origin == TaskOrigin.HUMAN.value).count() == 0

    db_session.refresh(fup)
    assert fup.status == "QUEUED"


def test_director_tool_schemas_honestly_mark_raw_outbound_tools_blocked():
    by_name = {item["function"]["name"]: item["function"]["description"] for item in AISalesDirector.TOOL_SCHEMAS}
    for name in ("meta_page_reply_or_post", "zalo_send_message_safe", "pancake_reply_safe"):
        desc = by_name[name]
        assert "BỊ CHẶN" in desc and "FAIL-CLOSED" in desc
        assert "cần FULL_AUTO hoặc chủ duyệt" not in desc
