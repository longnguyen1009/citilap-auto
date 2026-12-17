"""V5.2. Each case uses synthetic customers, local stock and simulated receipts."""
import json

import httpx
import pytest

from app.ai.chat_tools import execute_chat_consultant_tool
from app.ai.client import StatelessAIOrchestrator
from app.autosale.inbox_pro import (
    build_living_customer_memory, customer_opted_out, learn_confirmed_reply_from_inbox,
    trigger_ai_for_inbound_conversation,
)
from app.autosale.semantic_memory import prepare_chat_lesson, retrieve_similar_kb_examples
from app.catalog.adapter import CatalogAdapter
from app.content.guardrail import check_chat_evidence, validate_manual_comment_edit
from app.config import settings
from app.core.engine import set_stop_all
from app.core.kpi import MessengerAIConsultant
from app.core.models import (
    Account, Conversation, ConversationInboxState, KBExample, Message, Task, TaskSchedule, utcnow,
)
from app.core.worker import AccountWorkerOrchestrator


@pytest.fixture
def chat(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_select_model", "offline-v52")
    monkeypatch.setattr(settings, "smart_delay_seconds", 0)
    db = db_session
    set_stop_all(db, False)
    acc = db.get(Account, "acc_fanpage")
    acc.messenger_mode, acc.status, acc.stop_flag, acc.persona_id = "AI_AUTO", "ACTIVE", False, "sale_3"
    c = Conversation(id="v52", account_id=acc.id, channel_type="FANPAGE", sync_state="READY",
                     external_thread_id="meta_msg:qa:buyer", handoff_state="AI_AUTO")
    db.add(c)
    db.flush()
    db.add(Message(id="m52", conversation_id=c.id, account_id=acc.id, channel_type="FANPAGE",
                   external_msg_id="q52", sender_origin="CUSTOMER", content_text="ok"))
    db.commit()
    return c


@pytest.fixture
def stock():
    adapter = CatalogAdapter(source_mode="csv")
    adapter.set_snapshot_from_rows([
        dict(sku=sku, model_name="Model " + sku, specs_summary=f"RAM {ram} GB / SSD 512 GB", price_vnd=price,
             status="SAP_VE" if sku == "C" else "CON_HANG", source_updated_at=utcnow().isoformat())
        for sku, ram, price in [("A", 8, 10500000), ("B", 16, 11800000), ("C", 16, 14000000), ("D", 32, 10500000)]
    ])
    return adapter


def claim(stock, sku, text, *fields):
    return {"text": text, "sku": sku, "version": stock.get_snapshot().items_by_sku[sku].version, "fields": list(fields)}


def ask(db, c, stock, respond, latest="ok", history=(), memory=None):
    calls = []

    def provider(req):
        calls.append(json.loads(req.content)["messages"])
        result = respond(len(calls))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    result = StatelessAIOrchestrator(http_transport=httpx.MockTransport(provider)).execute_autonomous_chat_reply(
        db, account_id=c.account_id, entity_id=c.id, persona_id="sale_3", customer_text=latest,
        catalog_adapter=stock, conversation_history=[*history, f"[m52] KHÁCH: {latest}"], customer_memory=memory,
    )
    return *result, calls


@pytest.mark.parametrize("error", ["ram", "prices", "source", "missing", "changed"])
def test_model_sees_mismatch_and_revises_only_once(db_session, chat, stock, error):
    def respond(step):
        a = "Model A RAM 8 GB giá 10.500.000đ"
        b = "Model B RAM 16 GB giá 11.800.000đ"
        if step == 1 and error == "ram":
            a = a.replace("8 GB", "16 GB")
        if step == 1 and error == "prices":
            a, b = a.replace("10.500", "11.800"), b.replace("11.800", "10.500")
        if step == 2 and error == "changed":
            a = a.replace("10.500", "10.600")
        claims = [claim(stock, sku, text, "model", "price_vnd", "specs") for sku, text in [("A", a), ("B", b)]]
        if step == 1 and error == "source":
            claims[0]["sku"], claims[1]["sku"] = "B", "A"
            claims[0]["version"], claims[1]["version"] = claims[1]["version"], claims[0]["version"]
        if step == 1 and error == "missing":
            claims = []
        if step == 1 and error == "changed":
            from dataclasses import replace
            items = stock.get_snapshot().items_by_sku
            items["A"] = replace(items["A"], price_vnd=10600000)
        return {"decision": "reply", "reply_text": a + ". " + b, "claims": claims}

    ok, out, reason, calls = ask(db_session, chat, stock, respond)
    assert ok and len(calls) == 2, reason
    feedback = json.loads(calls[1][-1]["content"])
    assert "verification_error" in feedback
    assert "Model A RAM 8 GB" in out["reply_text"] and "Model B RAM 16 GB giá 11.800.000đ" in out["reply_text"]
    if error == "changed":
        assert feedback["current_catalog"][0]["price_vnd"] == 10600000 and "10.600.000đ" in out["reply_text"]


def test_negative_battery_and_fail_closed(db_session, chat, stock):
    text = "Máy này chưa có kết quả đo, em chưa thể hứa pin 10 tiếng."
    assert not validate_manual_comment_edit(text)[0]
    ok, out, _, calls = ask(db_session, chat, stock, lambda _: {
        "decision": "reply", "reply_text": text, "claims": [{"kind": "non_claim", "text": text}]})
    assert ok and out["reply_text"] == text and len(calls) == 1
    for sku, body, field in (("A", "RAM 16 GB", "specs"), ("C", "Giá 14.000.000đ", "price_vnd"),
                             ("A", "Pin 10 tiếng", "battery"), ("A", "Trả góp 1.050.000đ", "installment")):
        ok, out, reason, calls = ask(db_session, chat, stock, lambda _: {
            "decision": "reply", "reply_text": body, "claims": [claim(stock, sku, body, field)]})
        assert not ok and out is None and reason.startswith("BLOCKED_") and len(calls) == 2
    ok, out, _, _ = ask(db_session, chat, stock, lambda _: {
        "decision": "reply", "reply_text": "Model D 10.500.000đ",
        "claims": [claim(stock, "D", "Model D 10.500.000đ", "price_vnd")]})
    assert ok and out["referenced_skus"] == ["D"]


@pytest.mark.parametrize("text", ["RAM 512 GB / SSD 8 GB", "SSD 512 TB", "Màn 512 Hz", "RAM 8 GB và RAM 512 GB"])
def test_specs_require_correct_component_and_unit(stock, text):
    items = stock.get_snapshot().items_by_sku
    assert check_chat_evidence(text, [claim(stock, "A", text, "specs")], ["A"], items, stock, {}, "", {})


def test_single_sku_cannot_lend_price_or_digits_to_another_product(stock):
    items = stock.get_snapshot().items_by_sku
    body = "Model B giá 10.500.000đ"
    for text, span, field in [(body, body, "price_vnd"), ("RAM 512 GB", "512", "specs"),
                              ("512 TB", "512 TB", "specs")]:
        assert check_chat_evidence(text, [claim(stock, "A", span, field)], ["A"], items, stock, {}, "", {})
    correct = "RAM 8GB SSD 512 GB"
    assert not check_chat_evidence(correct, [claim(stock, "A", correct, "specs")], ["A"], items, stock, {}, "", {})


def test_stock_words_must_match_claim_and_row(stock):
    items = stock.get_snapshot().items_by_sku
    for sku, text in [("C", "Model C đang về"), ("A", "Model A có sẵn")]:
        source = dict(claim(stock, sku, text, "status"), status=items[sku].status)
        assert not check_chat_evidence(text, [source], [sku], items, stock, {}, "", {})
        wrong = "còn hàng" if sku == "C" else "sắp về"
        for body in (wrong, text + " và " + wrong):
            assert check_chat_evidence(body, [dict(source, text=body)], [sku], items, stock, {}, "", {})
        assert check_chat_evidence(text + ". " + wrong, [source], [sku], items, stock, {}, "", {})
    for body in ("Bên em có sẵn hàng", "RAM 512GB", "Máy hết hàng"):
        assert check_chat_evidence(body, [dict(text=body, kind="non_claim")], [], items, stock, {}, "", {})


def test_budget_and_old_quote_cannot_substitute_for_current_price(stock):
    for kind in ("customer", "historical_quote"):
        for span in ("11tr", "Giá bán 11tr"):
            assert check_chat_evidence("Giá bán 11tr", [dict(kind=kind, text=span)], [], {}, stock, {},
                                       "11tr", {"price_vnd": 11000000})


def test_latest_budget_supersedes_earlier_turn(db_session, chat, stock):
    def respond(_):
        return {"decision": "reply", "reply_text": "Ngân sách 15tr",
                "claims": [{"kind": "customer", "text": "15tr"}]}

    history = ["[m51] KHÁCH: 15tr"]
    ok, _, reason, _ = ask(db_session, chat, stock, respond, latest="Giảm xuống 11tr", history=history)
    assert not ok and reason == "BLOCKED_EVIDENCE:context"
    assert not ask(db_session, chat, stock, respond, latest="Mua cho người khác", history=history)[0]
    assert ask(db_session, chat, stock, respond, latest="ok", history=history)[0]


def test_new_buyer_excludes_old_quote_and_memory(db_session, chat, stock):
    memory = {"historical_quote": {"price_vnd": 15000000}, "living_conversation_context": "Máy cũ",
              "owner_preferences": "Nhắn ngắn", "v5_mode": "review"}
    history = ["[m49] KHÁCH: 15tr", "[m50] KHÁCH: Mua cho người khác", "[m51] KHÁCH: 11tr"]
    ok, out, _, calls = ask(db_session, chat, stock, lambda _: {
        "decision": "reply", "reply_text": "Tầm 11tr", "claims": [{"kind": "customer", "text": "11tr"}],
    }, history=history, memory=memory)
    assert ok and out["draft_only"]
    payload = json.loads(calls[0][1]["content"])
    assert payload["chronological_transcript"] == history[1:]
    assert payload["customer_memory"] == {"owner_preferences": "Nhắn ngắn"}
    assert memory["historical_quote"]["price_vnd"] == 15000000


def test_customer_preferences_beyond_window_are_scoped_and_corrected(db_session, chat, stock):
    db = db_session
    for i, (account, sender, text) in enumerate([
        (chat.account_id, "CUSTOMER", "Mình cần RAM 16GB, tầm 18tr, làm văn phòng"),
        (chat.account_id, "CUSTOMER", "Còn dùng Docker, cần RAM 32GB"),
        (chat.account_id, "CUSTOMER", "Không chơi game"),
        (chat.account_id, "AI", "Ngân sách 40tr"),
        ("acc_sale_1", "CUSTOMER", "Tầm 80tr"),
    ]):
        db.add(Message(id=f"pref{i}", conversation_id=chat.id, account_id=account, channel_type="FANPAGE",
                       external_msg_id=f"pref{i}", sender_origin=sender, content_text=text))
    db.commit()
    mem = build_living_customer_memory(db, chat)
    assert "40tr" not in str(mem) and "80tr" not in str(mem)
    for question in ("Ngân sách anh bao nhiêu?", "Anh dùng máy làm gì?", "Anh cần RAM bao nhiêu?"):
        ok, result, _, calls = ask(db, chat, stock, lambda n: {
            "decision": "reply", "reply_text": question if n == 1 else "Anh có cần máy nhẹ không?",
        }, memory=mem)
        earlier = json.loads(calls[0][1]["content"])["customer_memory"]["earlier_customer_turns"]
        assert "18tr" in str(earlier) and "RAM 32GB" in str(earlier)
        assert not any(line.startswith("[m52 ") for line in earlier)
        assert ok and len(calls) == 2 and result["reply_text"] == "Anh có cần máy nhẹ không?"
        assert "REPEATED_QUESTION" in calls[1][-1]["content"]


def test_older_reset_drops_old_needs_and_quote(db_session, chat, stock):
    mem = {"customer_turns": ["[a received] KHÁCH: tầm 20tr", "[b received] KHÁCH: mua cho người khác"],
           "historical_quote": {"price_vnd": 20000000}, "living_conversation_context": "khách cần gaming"}
    ok, _, _, calls = ask(db_session, chat, stock, lambda _: {
        "decision": "reply", "reply_text": "Ngân sách anh bao nhiêu?",
    }, memory=mem)
    assert ok and len(calls) == 1
    assert json.loads(calls[0][1]["content"])["customer_memory"] == {
        "earlier_customer_turns": ["[b received] KHÁCH: mua cho người khác"],
    }


def test_browse_and_buy_require_different_responses(db_session, chat, stock):
    ok, result, _, calls = ask(db_session, chat, stock, lambda n: {
        "decision": "reply", "purchase_stage": "browse",
        "reply_text": "Anh chốt đơn nhé!" if n == 1 else "Anh cứ tham khảo thêm nhé.",
    }, latest="Anh đang tham khảo, chưa muốn mua")
    assert ok and result["purchase_stage"] == "browse" and len(calls) == 2
    assert "BROWSE_NO_PRESSURE" in calls[1][-1]["content"]
    ok, result, _, calls = ask(db_session, chat, stock, lambda _: {
        "decision": "handoff", "purchase_stage": "buy", "reason": "Sale xác nhận giữ máy và nhận cọc",
    }, latest="Anh chốt con này, giữ giúp anh")
    assert ok and result["purchase_stage"] == "buy" and result["need_handoff"]
    assert not result["reply_text"] and len(calls) == 1


def test_browse_correction_cannot_bypass_or_trigger_handoff(db_session, chat, stock):
    mem = build_living_customer_memory(db_session, chat)
    ok, result, reason, calls = ask(db_session, chat, stock, lambda n: {
        "decision": "reply", "purchase_stage": "browse" if n == 1 else "buy",
        "reply_text": "Anh đặt cọc nhé!",
    }, latest="Anh chỉ tham khảo", memory=mem)
    assert not ok and not result and reason == "BROWSE_NO_PRESSURE" and len(calls) == 2


def test_unverified_specs_escalate_only_after_correction(db_session, chat, stock, monkeypatch):
    calls = []

    def respond(req):
        calls.append(req)
        text = "RAM 512 GB"
        answer = {"decision": "reply", "reply_text": text, "claims": [claim(stock, "A", text, "specs")]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    monkeypatch.setattr(StatelessAIOrchestrator, "_make_http_client",
                        lambda self: httpx.Client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply", lambda *a, **kw: pytest.fail("sent"))
    queued = trigger_ai_for_inbound_conversation(db_session, conversation_id=chat.id, customer_text="ok", commit=True)
    AccountWorkerOrchestrator(catalog_adapter=stock).run_account_tick(db_session, account_id=chat.account_id)
    db_session.refresh(chat)
    assert len(calls) == 2 and chat.handoff_state == "WAITING_HUMAN"
    task = db_session.get(Task, queued["task_id"])
    assert task.status == "CANCELLED_STALE" and "Sale cần xác minh cấu hình" in task.error_message
    assert db_session.get(ConversationInboxState, chat.id).is_unread
    assert not db_session.query(Message).filter_by(sender_origin="AI").count()


def test_copilot_values_and_context_must_match(stock):
    from app.autosale.copilot import calculate_installment
    items = stock.get_snapshot().items_by_sku
    ref = calculate_installment(stock, sku="A", down_payment_pct=30)
    plan = ref["plans"][0]
    body = f'{plan["monthly_vnd"]}đ mỗi tháng'
    source = dict(claim(stock, "A", body, "installment"), months=plan["months"])
    assert not check_chat_evidence(body, [source], ["A"], items, stock, {"A": ref}, "", {})
    assert check_chat_evidence("Giá bán " + body, [source], ["A"], items, stock, {"A": ref}, "", {})
    assert check_chat_evidence(body, [dict(source, months=6)], ["A"], items, stock, {"A": ref}, "", {})
    for kind in ("customer", "historical_quote"):
        body = "11.000.000đ"
        claims = [{"kind": kind, "text": body}]
        assert not check_chat_evidence(body, claims, [], items, stock, {}, "11tr", {"price_vnd": 11000000})
        assert check_chat_evidence(body, claims, [], items, stock, {}, "15tr", {"price_vnd": 15000000})


def test_no_implicit_price_or_model_digits_as_specs(stock):
    items = stock.set_snapshot_from_rows([dict(
        sku="16", model_name="Model 16", specs_summary="RAM 8 GB", price_vnd=10500000, status="CON_HANG",
        source_updated_at=utcnow().isoformat(),
    )]).items_by_sku
    for text in ("Model 16 RAM 16 GB", "Model 16 RAM 16GB"):
        bad = claim(stock, "16", text, "model", "specs")
        assert check_chat_evidence(text, [bad], ["16"], items, stock, {}, "", {})
    for text, span in (("12.000.000", "12.000.000"), ("12tr", "12"), ("12000000", "12000000")):
        assert check_chat_evidence(text, [dict(text=span, kind="non_claim")], [], items, stock, {}, "", {})


def test_single_decision_and_customer_opt_out(db_session, chat, stock, monkeypatch):
    ok, _, reason, _ = ask(db_session, chat, stock, lambda _: {"reply_text": "Thiếu quyết định"})
    assert not ok and reason == "INVALID_DECISION"
    for conflicting in (dict(action="wait"), dict(need_handoff=True), dict(draft_only=True), dict(opt_out=True)):
        ok, _, reason, _ = ask(db_session, chat, stock, lambda _: dict(
            decision="reply", reply_text="Dạ vâng", **conflicting))
        assert not ok and reason == "INVALID_DECISION"
    ok, answer, _, _ = ask(db_session, chat, stock, lambda _: {"decision": "opt_out"})
    assert ok and answer["opt_out"]
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply", lambda *a, **kw: (True, answer, "ok"))
    trigger_ai_for_inbound_conversation(db_session, conversation_id=chat.id, customer_text="ok", commit=True)
    AccountWorkerOrchestrator(catalog_adapter=stock).run_account_tick(db_session, account_id=chat.account_id)
    assert customer_opted_out(db_session, chat.id) and chat.handoff_state == "WAITING_HUMAN"
    assert not db_session.query(Message).filter_by(sender_origin="AI").count()


@pytest.mark.parametrize("path", ["connector", "chatwoot", "draft"])
@pytest.mark.parametrize("action", ["wait", "error", "handoff", "draft"])
def test_no_send_and_only_explicit_handoff(db_session, chat, stock, monkeypatch, path, action):
    db = db_session
    if path == "draft":
        chat.handoff_state = "AI_DRAFT"
        db.commit()
    before = chat.handoff_state
    out = dict(decision=action, reply_text="Bản thử" if action == "draft" else "",
               reason="Chờ phản hồi", sale_request="Kiểm tra ảnh máy", updated_customer_context="Khách đang đọc")
    result = (False, None, "BLOCKED_EVIDENCE:missing_claim") if action == "error" else (True, out, "ok")
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply", lambda *a, **kw: result)
    if path == "chatwoot":
        res = MessengerAIConsultant(catalog_adapter=stock).handle_customer_turn(db, conversation_id=chat.id, customer_text="ok")
        assert not res["task_id"]
    else:
        res = trigger_ai_for_inbound_conversation(db, conversation_id=chat.id, customer_text="ok", catalog_adapter=stock, commit=True)
        if path == "connector":
            task = db.get(Task, res["task_id"])
            res = AccountWorkerOrchestrator(catalog_adapter=stock).run_account_tick(db, account_id=chat.account_id)
            assert task.status == "CANCELLED_STALE"
    db.refresh(chat)
    assert chat.handoff_state == ("WAITING_HUMAN" if action == "handoff" else before)
    assert not db.query(TaskSchedule).count() and not db.query(Message).filter_by(sender_origin="AI").count()
    memory = build_living_customer_memory(db, chat)
    if action == "wait":
        assert res["action"] == "AI_WAIT" and "Khách đang đọc" in memory["living_conversation_context"]
        assert memory["sale_request"]["request"] == "Kiểm tra ảnh máy"
    if action == "draft":
        assert db.get(ConversationInboxState, chat.id).ai_draft_text == "Bản thử"
        assert not memory["living_conversation_context"]


@pytest.mark.parametrize("sku,change", [
    ("A", {"specs_summary": "RAM 32 GB"}), ("A", {"price_vnd": 10600000}),
    ("A", {"status": "HET_HANG"}), ("C", {"status": "HET_HANG"}),
])
def test_changed_stock_stops_dispatch_without_handoff(db_session, chat, stock, monkeypatch, sku, change, tmp_path):
    text = f"Model {sku} đang về" if sku == "C" else "Model A RAM 8 GB"
    source = (dict(claim(stock, sku, text, "status"), status="SAP_VE") if sku == "C"
              else claim(stock, sku, text, "specs"))
    ok, answer, reason, _ = ask(db_session, chat, stock, lambda _: {
        "decision": "reply", "reply_text": text, "claims": [source]})
    assert ok, reason
    row = stock.get_snapshot().items_by_sku[sku].commercial_fingerprint() | change
    stock.csv_path = tmp_path / "changed.csv"
    stock.csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n"
        f"{sku},Model {sku},{row['specs_summary']},{row['price_vnd']},{row['status']},{utcnow().isoformat()}\n",
        encoding="utf8")
    assert not stock.is_stale() and stock.get_snapshot().items_by_sku[sku].version == source["version"]
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply", lambda *a, **kw: (True, answer, "ok"))
    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply", lambda *a, **kw: pytest.fail("sent"))
    result = trigger_ai_for_inbound_conversation(db_session, conversation_id=chat.id, customer_text="ok", commit=True)
    AccountWorkerOrchestrator(catalog_adapter=stock).run_account_tick(db_session, account_id=chat.account_id)
    assert db_session.get(Task, result["task_id"]).status == "BLOCKED_CATALOG_CHANGED"
    assert stock.get_snapshot().items_by_sku[sku].commercial_fingerprint() == row
    assert chat.handoff_state == "AI_AUTO"


@pytest.mark.parametrize("sent", [True, False])
def test_lesson_after_receipt_is_private_until_approved(db_session, stock, chat, monkeypatch, sent):
    db = db_session
    lesson = {"situation": "Khách thay đổi ngân sách", "guidance": "Ưu tiên mức mới nhất khách đã xác nhận"}
    for unsafe in ("0901234567", "a@b.vn", "giá 12tr", "https://example.org"):
        assert not prepare_chat_lesson(dict(lesson, guidance=unsafe), "sale_3")
    ok, answer, _, calls = ask(db, chat, stock, lambda _: {
        "decision": "reply", "reply_text": "Dạ vâng", "lesson": lesson, "sale_request": "Chụp ảnh giúp khách"})
    assert ok and answer["lesson"] and len(calls) == 1
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply", lambda *a, **kw: (True, answer, "ok"))
    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply",
                        lambda *a, **kw: {"ok": True, "message_id": "receipt"} if sent else {"ok": True})
    res = trigger_ai_for_inbound_conversation(db, conversation_id=chat.id, customer_text="ok", commit=True)
    task = db.get(Task, res["task_id"])
    AccountWorkerOrchestrator(catalog_adapter=stock).run_account_tick(db, account_id=chat.account_id)
    assert task.status == ("SUCCEEDED" if sent else "UNCERTAIN")
    from app.core.kpi import compute_business_kpi_report

    direct = compute_business_kpi_report(db).chat_performance["direct"]
    assert direct["inbound_to_decision_ms"]["n"] == 1
    assert ("inbound_to_receipt_ms" in direct) == sent
    row = db.query(KBExample).filter_by(category="CHAT_LESSON").one_or_none()
    if not sent:
        assert row is None
        return
    assert row and not row.is_approved
    assert db.get(ConversationInboxState, chat.id).is_unread
    def search(persona):
        return retrieve_similar_kb_examples(db, query_text="ngân sách", category="CHAT_LESSON", persona_id=persona)
    assert not search("sale_3")
    row.is_approved = True
    db.commit()
    assert search("sale_3")[0]["sale_answer"] == lesson["guidance"] and not search("sale_2")
    tool = execute_chat_consultant_tool(db, tool_name="search_knowledge", persona_id="sale_3",
                                        arguments={"query": "ngân sách"}, catalog_adapter=stock)
    assert any(e["source"] == "CHAT_LESSON" and e["sale_style_a"] == lesson["guidance"]
               for e in tool["learned_style_examples"])
    row.is_approved = False
    db.commit()
    assert not search("sale_3")


def test_owner_example_binds_question_before_dispatch(db_session, chat):
    db = db_session
    customer = db.get(Message, "m52")
    customer.content_text = "Em nhận máy tại cửa hàng được không?"
    db.add(Message(id="later", conversation_id=chat.id, account_id=chat.account_id, channel_type="FANPAGE",
                   external_msg_id="late", sender_origin="CUSTOMER", content_text="Shop có sửa máy không?"))
    db.commit()
    kwargs = dict(conversation_id=chat.id, customer_message_id="m52", instruction="Chỉ dẫn riêng",
                  sent_text="Dạ anh có thể đến trực tiếp cửa hàng ạ.")
    assert learn_confirmed_reply_from_inbox(db, **kwargs)["learned"]
    row = db.query(KBExample).filter_by(approved_by="owner_inbox_confirmed").one()
    assert row.customer_question == customer.content_text and "Chỉ dẫn" not in row.customer_question
    customer.content_text = ""
    db.commit()
    assert not learn_confirmed_reply_from_inbox(db, **kwargs)["learned"]


def test_knowledge_pages_scope_and_failure(db_session, chat, stock, monkeypatch):
    from app.autosale import semantic_memory

    def read(query, offset=0, persona="sale_3"):
        return execute_chat_consultant_tool(db_session, tool_name="search_knowledge", persona_id=persona,
                                            arguments={"query": query, "top_k": 1, "offset": offset}, catalog_adapter=stock)

    for i in range(2):
        db_session.add(KBExample(id=f"kb_{i}", customer_question="Mua hàng", sale_answer="Được ạ",
                                 persona_id="sale_3", embedding_json='{"mua": 1}'))
    db_session.commit()
    first = read("mua")
    assert first["ok"] and first["next_offset"] == 1
    second = read("mua", first["next_offset"])
    assert second["next_offset"] is None
    assert second["learned_style_examples"] != first["learned_style_examples"]
    assert read("kb_0")["learned_style_examples"][0]["id"] == "kb_0"
    assert not read("kb_0", persona="sale_1")["learned_style_examples"]

    def unavailable(*args, **kwargs):
        raise OSError("private path")

    monkeypatch.setattr(semantic_memory, "retrieve_similar_kb_examples", unavailable)
    failed = read("mua")
    assert not failed["ok"] and failed["source_errors"] == ["KB_READ_FAILED"]


@pytest.mark.parametrize("purpose", ["group", "followup", "stock"])
def test_shadow_never_dispatches(db_session, chat, stock, monkeypatch, purpose):
    from app.autosale import shadow
    from app.core.models import DiscoveredPost, FollowUpSchedule

    db = db_session
    acc = db.get(Account, chat.account_id)
    acc.group_mode = "SHADOW"
    db.add(DiscoveredPost(id="post", group_id="grp_sv", status="SHADOW_LOGGED", assigned_account_id=acc.id,
                          content_text="Tư vấn máy văn phòng"))
    db.add(FollowUpSchedule(id="due", account_id=acc.id, conversation_id=chat.id, due_at=utcnow()))
    db.commit()
    if purpose == "stock":
        from types import SimpleNamespace
        monkeypatch.setattr(shadow, "tag_for", lambda *_: SimpleNamespace(tag_key=shadow.WATCH))
        monkeypatch.setattr(shadow, "match", lambda *_: True)
    key = {"stock": chat.id, "group": "post", "followup": "due"}[purpose]

    def respond(req):
        body = json.loads(json.loads(req.content)["messages"][1]["content"])
        assert "Chỉ thử nháp" in body["sale_instruction"]
        if purpose == "group":
            assert not body["chronological_transcript"]
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"decision":"wait"}'}}]})

    monkeypatch.setattr(StatelessAIOrchestrator, "_make_http_client",
                        lambda self: httpx.Client(transport=httpx.MockTransport(respond)))
    out = shadow.preview(db, stock, purpose, key)
    assert out["ok"] and out["decision"] == "wait" and not out["draft"]
    assert not db.query(Task).count() and db.get(FollowUpSchedule, "due").status == "SCHEDULED"
    set_stop_all(db, True)
    assert not shadow.preview(db, stock, purpose, key)["ok"]


def test_photo_requires_exact_message_and_digest(db_session, chat, stock, monkeypatch, tmp_path):
    import hashlib

    from PIL import Image

    from app.autosale import inbox_pro

    monkeypatch.setattr(inbox_pro, "INBOUND_MEDIA_CACHE_DIR", tmp_path)
    photo = tmp_path / "inb_0123456789abcdef.png"
    Image.new("RGB", (4, 4)).save(photo)
    text = f"Xem máy giúp em\n[Ảnh đính kèm: Ảnh Messenger](/api/media/inbound/{photo.name})"
    db_session.get(Message, "m52").content_text = text
    db_session.commit()
    seen = []

    def respond(req):
        seen.append(json.loads(req.content)["messages"][1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"decision":"wait"}'}}]})

    ai = StatelessAIOrchestrator(http_transport=httpx.MockTransport(respond))
    digest = hashlib.sha256(photo.read_bytes()).hexdigest()
    for allowed in ({}, {"other": digest}, {"m52": "bad"}, {"m52": digest}):
        monkeypatch.setattr(settings, "ai_approved_inbound_images", allowed)
        assert ai.execute_autonomous_chat_reply(
            db_session, account_id=chat.account_id, entity_id=chat.id, persona_id="sale_3", customer_text=text,
            catalog_adapter=stock, conversation_history=["[m52] KHÁCH: " + text],
        )[0]
    assert all(isinstance(turn, str) and "chưa đọc được" in turn and photo.name not in turn for turn in seen[:-1])
    assert seen[-1][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert photo.name not in seen[-1][0]["text"]


def test_product_image_approval_does_not_grant_attachment(db_session, stock, monkeypatch):
    from app.core.models import MediaAsset, MediaFolder

    db_session.add(MediaFolder(id="folder", slug="folder", name="folder"))
    db_session.flush()
    db_session.add(MediaAsset(id="asset", folder_id="folder", file_name="pic.jpg", sku="A", sha256_hex="b"*64))
    db_session.commit()

    def images():
        return execute_chat_consultant_tool(db_session, tool_name="get_product_images",
                                            arguments={"sku": "A"}, catalog_adapter=stock)

    assert not images()["media_library_assets"][0]["verified_product"]
    monkeypatch.setattr(settings, "ai_verified_product_images", {"b"*64: "A"})
    db_session.info["trial_task"] = "locked"
    result = images()
    assert result["media_library_assets"][0]["verified_product"]
    assert not result["can_attach_internal"] and "attach_markdown" not in result["media_library_assets"][0]
