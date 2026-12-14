"""V5.1 frozen synthetic replay. Never ingest these conversations into the shop KB."""
import json

import httpx
import pytest

from app.ai.client import StatelessAIOrchestrator
from app.ai.chat_tools import build_shared_autonomous_system_prompt, execute_chat_consultant_tool
from app.autosale import advisor_memory
from app.autosale.inbox_pro import (
    build_conversation_history_with_profile,
    build_living_customer_memory,
    save_conversation_ai_draft,
    trigger_ai_for_inbound_conversation,
)
from app.brain.customer_profiles import (
    get_customer_profile_context,
    record_ai_consultation_thought,
    refresh_customer_profile,
    save_manual_customer_profile,
)
from app.brain.skills import list_enabled_skills
from app.brain.vault import get_brain_root
from app.config import settings
from app.core.models import Conversation, ConversationInboxState, ConversationInternalNote, Message, Task

# Older statement, Sale's standing instruction, customer's new turn.
CASES = [
    ("Tìm máy tầm 15 triệu", "Khách có thể đổi ngân sách", "Giờ chỉ còn 12 triệu"),
    ("Mình cần máy học", "Khách học kiến trúc", "Chạy được phần mềm dựng hình không?"),
    ("Cho anh ảnh thật", "Sale đã nhận chụp ảnh, chưa gửi", "Máy đó RAM bao nhiêu?"),
    ("Anh thích máy gọn", "Anh thường mang máy đi họp", "Nặng mấy cân?"),
    ("Máy cho mẹ", "Mẹ thích chữ to", "Có bàn phím sáng không?"),
    ("Laptop kế toán", "Bên mình đã hỏi phần mềm", "Dùng Misa em nhé"),
    ("Cần máy xuất hai màn", "Không cần màn cảm ứng", "Cổng nào dùng được?"),
    ("Tôi muốn thử trực tiếp", "Khách ở xa", "Chủ nhật có mở cửa?"),
    ("Em không muốn mua cũ", "Khách muốn xem hiện trạng", "Máy này đã dùng lâu chưa?"),
    ("Mình chọn máy đầu tiên", "Đã hẹn kiểm tra pin", "Có kết quả chưa?"),
    ("Mua giúp người thân", "Khách không muốn gọi điện", "Nhắn ở đây thôi"),
    ("Tôi mua cho công ty", "Chỉ trao đổi bằng tin nhắn", "Có xuất hóa đơn không?"),
    ("Ship về tỉnh", "Sale chưa xác nhận lịch vận chuyển", "Khi nào tới?"),
    ("Tôi muốn xem video", "Đang chờ bộ phận kho", "Có màu bạc không?"),
    ("Trước muốn gaming", "Yêu cầu có thể đã thay đổi", "Giờ chỉ cần máy văn phòng"),
    ("Mình có khoảng mười triệu", "Không cần mời đến shop", "Muốn xem mẫu rẻ hơn"),
    ("Đang phân vân hai máy", "Khách quan tâm cân nặng", "Cái thứ hai nhẹ hơn à?"),
    ("Đang tìm máy cho em gái", "Trả lời ngắn gọn", "Em ấy học đồ họa"),
    ("Mình hay đi công tác", "Không hứa thời lượng chưa đo", "Dùng pin được bao lâu?"),
    ("Khách ở Hà Nội", "Khách đang thay đổi địa chỉ nhận", "Ship Đà Nẵng nhé"),
    ("Tôi định trả góp", "Đã nhận câu hỏi về kỳ hạn", "Nếu trả trước một nửa thì sao?"),
    ("Đừng gửi ảnh nữa", "Chỉ gửi chữ", "So sánh giúp hai máy"),
    ("Em phải xin ý kiến bố", "Khách đang cân nhắc", "ok"),
    ("Giữ máy giúp chị", "Kho chưa xác nhận giữ hàng", "ok"),
    ("Anh quan tâm bảo hành", "Không hứa chính sách ngoài tài liệu", "Bị lỗi thì xử lý sao?"),
    ("Cần máy chạy Linux", "Khách không cần Windows", "Có nâng cấp được ổ cứng?"),
    ("Báo giá cho anh hôm qua", "Giá cũ chỉ để tham khảo", "Giá hôm nay thế nào?"),
    ("Mình đổi ý", "Tư vấn bằng tiếng Việt", "14 inch nhé\nMàu đen"),
    ("Còn máy không?", "Giữ giọng tự nhiên", "Còn máy không?"),
    ("Có nhận đổi máy cũ?", "Sale đã nhận định giá", "Mẫu em vừa nói còn không?"),
]


@pytest.fixture
def chat(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "offline")
    monkeypatch.setattr(settings, "ninerouter_select_model", "citilap-pool")
    conv = Conversation(id="v51", account_id="acc_fanpage", channel_type="FANPAGE",
                        external_thread_id="qa", handoff_state="AI_DRAFT")
    db_session.add(conv)
    db_session.commit()
    return conv


def message(db, conv, mid, body, role="CUSTOMER"):
    row = Message(id=mid, account_id=conv.account_id, conversation_id=conv.id, channel_type=conv.channel_type,
                  external_msg_id="remote_" + mid, content_text=body, sender_origin=role)
    db.add(row)
    db.flush()
    return row


@pytest.mark.parametrize(("first", "instruction", "latest"), CASES, ids=[f"case-{i:02}" for i in range(1, 31)])
def test_replay(db_session, chat, catalog_fixture, first, instruction, latest):
    db = db_session
    old = message(db, chat, "old", first)
    db.add(ConversationInternalNote(id="private", conversation_id=chat.id, author="Sale", note_text="PRIVATE_TEST"))
    db.commit()
    advisor_memory.replace(db, chat.id, chat.context_version, "edit", correction=instruction)
    new = message(db, chat, "new", latest)
    db.commit()
    history = build_conversation_history_with_profile(db, chat.id, [new, old], include_profile=False)
    captured = []

    def respond(req):
        captured.append(json.loads(json.loads(req.content)["messages"][1]["content"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"decision": "reply", "reply_text":"Dạ."}'}}]})

    ok, _, reason = StatelessAIOrchestrator(http_transport=httpx.MockTransport(respond)).execute_autonomous_chat_reply(
        db, account_id=chat.account_id, entity_id=chat.id, persona_id="sale_3", customer_text=latest,
        catalog_adapter=catalog_fixture, conversation_history=history, customer_memory=build_living_customer_memory(db, chat),
    )
    assert ok, reason
    turn, = captured
    data = json.dumps(turn, ensure_ascii=False)
    assert "PRIVATE_TEST" not in data and instruction in data
    assert turn["customer_latest_message"] == latest
    previous, = turn["chronological_transcript"]
    assert first in previous and "old" in previous and "received" in previous
    assert "new" in str(turn["inbound_messages"])
    assert "sale_instruction" in turn and not turn["sale_instruction"]


def test_repeated_burst_and_guided_reply_after_sale(db_session, chat, catalog_fixture):
    db = db_session
    rows = [message(db, chat, f"q{i}", "Còn không?") for i in range(3)]
    rows.append(message(db, chat, "s", "Đang kiểm tra", "HUMAN_CHATWOOT"))
    db.commit()
    captured = []

    def respond(req):
        captured.append(json.loads(json.loads(req.content)["messages"][1]["content"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"decision": "reply", "reply_text":"Dạ."}'}}]})

    ok, _, reason = StatelessAIOrchestrator(http_transport=httpx.MockTransport(respond)).execute_autonomous_chat_reply(
        db, account_id=chat.account_id, entity_id=chat.id, persona_id="sale_3",
        customer_text="Còn không?\nCòn không?", sale_instruction="Chỉ lượt này", catalog_adapter=catalog_fixture,
        conversation_history=build_conversation_history_with_profile(db, chat.id, rows[::-1]),
        customer_memory=build_living_customer_memory(db, chat),
    )
    assert ok, reason
    turn, = captured
    assert [meta.split()[0] for meta in turn["inbound_messages"]] == ["q1", "q2"]
    assert json.dumps(turn, ensure_ascii=False).count("Còn không?") == 3
    assert turn["sale_instruction"] == "Chỉ lượt này" and "Chỉ lượt này" not in str(build_living_customer_memory(db, chat))
    assert "Đang kiểm tra" in turn["chronological_transcript"][-1]


def test_index_and_exact_skill(catalog_fixture):
    root = get_brain_root()
    skills = list_enabled_skills(root)
    prompt = build_shared_autonomous_system_prompt("sale_3")
    assert len(skills) >= 13 and "luôn chốt cuối tin" not in prompt
    for sk in skills:
        assert f"{sk['slug']} | {sk['name']}" in prompt
        read = execute_chat_consultant_tool(None, tool_name="search_knowledge",
                                            arguments={"query": sk["slug"]}, catalog_adapter=catalog_fixture)
        assert read["skill"] == sk["slug"] and read["content"]


def test_edit_reset_and_resummary(db_session, chat, catalog_fixture, monkeypatch):
    db = db_session
    old = message(db, chat, "old", "OLD_HISTORY")
    record_ai_consultation_thought(db, conversation_id=chat.id, updated_context="OLD_PROFILE")
    advisor_memory.replace(db, chat.id, chat.context_version, "edit", correction="Chờ kho 0901234567")
    assert "0901234567" not in str(build_living_customer_memory(db, chat))
    advisor_memory.replace(db, chat.id, chat.context_version, "clear")
    assert not build_living_customer_memory(db, chat)["owner_preferences"]
    assert "OLD_PROFILE" in build_living_customer_memory(db, chat)["living_conversation_context"]
    advisor_memory.replace(db, chat.id, chat.context_version, "reset")
    assert build_living_customer_memory(db, chat)["awaiting_new_turn"]
    assert refresh_customer_profile(db, conversation_id=chat.id)["status"] == "skipped:no_messages"
    advisor_memory.replace(db, chat.id, chat.context_version, "edit", correction="Chỉ trao đổi qua tin nhắn")
    assert build_living_customer_memory(db, chat)["awaiting_new_turn"]
    fresh = message(db, chat, "fresh", "NEW_HISTORY")
    db.commit()
    recent = build_conversation_history_with_profile(db, chat.id, [fresh, old])
    deep = execute_chat_consultant_tool(db, tool_name="get_chat_history", arguments={"before_offset": 0},
                                       catalog_adapter=catalog_fixture, account_id=chat.account_id, conversation_id=chat.id)
    assert recent == deep["messages"] and "NEW_HISTORY" in str(recent) and "OLD_" not in str(recent)

    seen = []

    def summarize(conv, messages, existing):
        seen.append(([m.id for m in messages], existing))
        return "NEW_PROFILE"

    monkeypatch.setattr("app.brain.customer_profiles._summarize_profile_via_9router", summarize)
    assert refresh_customer_profile(db, conversation_id=chat.id)["status"] == "updated"
    assert seen == [(["fresh"], "")]
    assert get_customer_profile_context(db, chat.id) == "NEW_PROFILE"


def test_manual_profile_invalidates_only_unsent_ai_work(db_session, chat):
    db = db_session
    initial = chat.context_version
    save_conversation_ai_draft(db, chat.id, draft_text="OLD_DRAFT", context_version=initial)
    for state in ("PENDING", "LEASED", "SENDING", "UNCERTAIN", "HUMAN"):
        db.add(Task(id=state, account_id=chat.account_id, conversation_id=chat.id, idempotency_key=state,
                    type="MESSENGER_SEND", origin="HUMAN" if state == "HUMAN" else "AI",
                    status="PENDING" if state == "HUMAN" else state))
    db.commit()
    assert save_manual_customer_profile(db, conversation_id=chat.id, profile_text="NEW_PROFILE", expected_version=0)["ok"]
    assert chat.context_version == initial + 1 and not db.get(ConversationInboxState, chat.id).ai_draft_text
    assert [db.get(Task, t).status for t in ("PENDING", "LEASED", "SENDING", "UNCERTAIN", "HUMAN")] == [
        "CANCELLED_STALE", "CANCELLED_STALE", "SENDING", "UNCERTAIN", "PENDING"]
    stale = record_ai_consultation_thought(db, conversation_id=chat.id, updated_context="STALE",
                                           expected_context_version=initial)
    assert not stale["ok"] and get_customer_profile_context(db, chat.id) == "NEW_PROFILE"
    with pytest.raises(ValueError, match="đã thay đổi"):
        advisor_memory.replace(db, chat.id, initial, "edit", correction="STALE")
    record_ai_consultation_thought(db, conversation_id=chat.id, preview_only=True, updated_context="DRAFT")
    assert build_living_customer_memory(db, chat)["living_conversation_context"] == "NEW_PROFILE"
    long_note = "Hồ sơ do Sale nhập. " * 60 + "Giữ phần cuối."
    save_manual_customer_profile(db, conversation_id=chat.id, profile_text=long_note)
    record_ai_consultation_thought(db, conversation_id=chat.id, preview_only=True, reply_preview="DRAFT")
    assert get_customer_profile_context(db, chat.id, include_activity=False) == long_note
    record_ai_consultation_thought(db, conversation_id=chat.id, updated_context="Thông tin khách xác nhận")
    profile = get_customer_profile_context(db, chat.id, include_activity=False)
    assert profile.count(long_note) == 1 and "Thông tin khách xác nhận" in profile


def test_delivery_evidence_shared_by_history_and_profile(db_session, chat, catalog_fixture, monkeypatch):
    db = db_session
    rows = []
    for status in ("PENDING", "FAILED", "UNCERTAIN", "SUCCEEDED"):
        mid = "m_" + status
        rows.append(message(db, chat, mid, "TEXT_" + status, "HUMAN_CHATWOOT"))
        db.add(Task(id=status, account_id=chat.account_id, conversation_id=chat.id, type="MESSENGER_SEND",
                    origin="HUMAN", idempotency_key=status, status=status, payload_json=json.dumps({"local_message_id": mid})))
    rows.append(message(db, chat, "draft", "[AI NHÁP PRIVATE NOTE] SECRET_DRAFT", "AI"))
    recorded = message(db, chat, "recorded", "NOT_DELIVERED", "HUMAN_CHATWOOT")
    recorded.external_msg_id = "m_hum_ui_recorded"
    rows.append(recorded)
    db.commit()
    history = build_conversation_history_with_profile(db, chat.id, rows[::-1])
    deep = execute_chat_consultant_tool(db, tool_name="get_chat_history", arguments={"before_offset": 0},
                                       catalog_adapter=catalog_fixture, account_id=chat.account_id, conversation_id=chat.id)
    assert history == deep["messages"]
    assert all(state in str(history) for state in ("pending", "failed", "uncertain", "sent", "recorded_only"))
    assert str(history).count("TEXT_") == 1 and "TEXT_SUCCEEDED" in str(history)
    assert "SECRET_DRAFT" not in str(history) and "NOT_DELIVERED" not in str(history)
    seen = []
    monkeypatch.setattr("app.brain.customer_profiles._summarize_profile_via_9router",
                        lambda conv, msgs, existing: seen.extend(m.id for m in msgs))
    refresh_customer_profile(db, conversation_id=chat.id)
    assert seen == ["m_SUCCEEDED"]


def test_discarded_draft_cannot_update_facts(db_session, chat, monkeypatch, catalog_fixture):
    db = db_session
    message(db, chat, "q", "Ảnh đâu rồi?")
    record_ai_consultation_thought(db, conversation_id=chat.id, updated_context="Sale đang chụp")
    draft = {"reply_text": "Đây ạ", "updated_customer_context": "Đã gửi ảnh", "referenced_skus": []}
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply", lambda *a, **kw: (True, draft, "ok"))
    result = trigger_ai_for_inbound_conversation(db, conversation_id=chat.id, customer_text="Ảnh đâu rồi?",
                                                 catalog_adapter=catalog_fixture, commit=True)
    assert result["action"] == "AI_DRAFT_GENERATED"
    advisor_memory.replace(db, chat.id, chat.context_version, "edit", correction="Đợi kho xác nhận")
    memory = build_living_customer_memory(db, chat)
    assert memory["living_conversation_context"] == "Sale đang chụp" and "Đã gửi ảnh" not in str(memory)
    assert not db.get(ConversationInboxState, chat.id).ai_draft_text
