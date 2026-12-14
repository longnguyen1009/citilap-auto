"""Offline chat orchestrator contract. No real channels, database, API credits or messages."""
import json
import unittest
from unittest.mock import Mock, patch

from app.ai.client import StatelessAIOrchestrator


class ChatContract(unittest.TestCase):
    def setUp(self):
        self.ai = StatelessAIOrchestrator(mode="cloud_ai")
        self.ai._record_audit_log = Mock()
        self.adapter = Mock()
        self.adapter.get_all_distinct_consultation_items.return_value = []
        self.provider = Mock()
        for target, value in [
            ("app.brain.vault.build_deep_autonomous_brain_context", Mock(return_value="")),
            ("app.autosale.semantic_memory.retrieve_similar_kb_examples", Mock(return_value=[])),
            ("app.ai.providers.call_cloud_chat_completion", self.provider),
        ]:
            mocked = patch(target, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def run_chat(self, question, reply, history=None, channel="FANPAGE", **decision):
        if not {"draft_only", "need_handoff", "opt_out"}.intersection(decision):
            decision["decision"] = "reply"
        content = json.dumps(dict(reply_text=reply, referenced_skus=[], **decision))
        self.provider.return_value = True, {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }, {}
        return self.ai.execute_autonomous_chat_reply(
            Mock(), account_id="fixture", entity_id="conversation", persona_id="sale_1",
            customer_text=question, catalog_adapter=self.adapter, conversation_history=history,
            customer_memory={"channel_type": channel, "sales_facts": {"target": 25000000},
                             "living_conversation_context": "Hôm trước khách hỏi Y7000 2024."},
        )

    def test_live_turn_has_context_without_app_interpretation(self):
        history = ["[1] KHÁCH: Y7000 2024", "[2] SALE CITILAP: Anh cần dùng làm gì?"]
        question = "Bỏ mẫu cũ nhé, mình có 15 triệu, cần máy gọn."
        reply = "Anh hay mang máy đi đâu ạ?"
        for channel in ("ZALO", "FANPAGE", "PERSONAL"):
            ok, result, _ = self.run_chat(question, reply, history, channel,
                                          updated_customer_context="Khách cần máy gọn.")
            self.assertTrue(ok)
            self.assertEqual(result["reply_text"], reply)
            self.assertEqual(result["updated_customer_context"], "Khách cần máy gọn.")
            payload = json.loads(self.provider.call_args.args[0][1]["content"])
            self.assertEqual(payload["customer_memory"], {"channel_type": channel,
                             "living_conversation_context": "Hôm trước khách hỏi Y7000 2024."})
            self.assertEqual(payload["chronological_transcript"], history)
            self.assertEqual(payload["customer_latest_message"], question)
            self.assertNotIn("sales_plan", payload)
            audit = self.ai._record_audit_log.call_args.kwargs
            self.assertGreaterEqual(audit["latency_ms"], 0)
            attempt, = audit["attempts"]
            self.assertEqual((attempt["tokens_in"], attempt["tokens_out"]), (120, 30))
            self.assertEqual(attempt["sales_route"], "auto")
            self.assertNotIn("sales_score", attempt)
        self.assertEqual(self.provider.call_count, 3)

    def test_model_decides_consent_handoff_and_draft(self):
        for question, decision, route in [
            ("đừng liên hệ", {"opt_out": True}, "handoff"),
            ("cho gặp nhân viên", {"need_handoff": True}, "handoff"),
            ("xem thêm nhé", {"draft_only": True}, "draft"),
            ("Bạn mình dặn ‘đừng liên hệ’, còn mình vẫn muốn tư vấn", {}, "auto"),
        ]:
            ok, result, _ = self.run_chat(question, "Dạ", **decision)
            self.assertTrue(ok)
            self.assertEqual(result["quality"]["route"], route)
            self.assertEqual(result["reply_text"], "" if route == "handoff" else "Dạ")
            self.assertEqual(result["opt_out"], decision.get("opt_out", False))
            self.assertEqual(result["draft_only"], route == "draft")
        self.assertEqual(self.provider.call_count, 4)

    def test_explicit_handoff_needs_no_customer_reply(self):
        ok, result, _ = self.run_chat("máy bị lỗi", "", need_handoff=True)
        self.assertTrue(ok)
        self.assertTrue(result["need_handoff"])
        self.provider.assert_called_once()

    def test_invalid_flags_never_send(self):
        for flag in ("draft_only", "need_handoff", "opt_out"):
            ok, result, info = self.run_chat("Xin chào", "Dạ", **{flag: "false"})
            self.assertFalse(ok)
            self.assertIsNone(result)
            self.assertEqual(info, "INVALID_REPLY_FLAGS")

    def test_manual_reset_does_not_replay_previous_message(self):
        result = self.ai.execute_autonomous_chat_reply(
            Mock(), account_id="fixture", entity_id="conversation", persona_id="sale_1",
            customer_text="Y7000 2024", catalog_adapter=self.adapter,
            customer_memory={"awaiting_new_turn": True},
        )
        self.assertFalse(result[0])
        self.provider.assert_not_called()

    def test_no_rewrite_on_repeated_question(self):
        text = "Em sẽ kiểm tra đúng mẫu máy giúp mình nhé."
        ok, result, _ = self.run_chat("Bạn nói lại giúp mình", text, ["[1] SALE CITILAP: " + text])
        self.assertTrue(ok)
        self.assertEqual(result["reply_text"], text)
        self.provider.assert_called_once()
