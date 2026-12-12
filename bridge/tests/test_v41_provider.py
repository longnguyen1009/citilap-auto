"""Offline chat orchestrator contract. No real channels, database, API credits or messages."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.ai.client import StatelessAIOrchestrator


class ChatContract(unittest.TestCase):
    def setUp(self):
        self.ai = StatelessAIOrchestrator(mode="cloud_ai")
        self.ai._record_audit_log = Mock()
        self.adapter = Mock()
        self.adapter.get_all_distinct_consultation_items.return_value = []
        self.adapter.prepare_snapshot.return_value = SimpleNamespace(items_by_sku={})
        self.provider = Mock()
        for target, value in [
            ("app.brain.vault.build_deep_autonomous_brain_context", Mock(return_value="")),
            ("app.autosale.semantic_memory.retrieve_similar_kb_examples", Mock(return_value=[])),
            ("app.ai.providers.call_cloud_chat_completion", self.provider),
            ("app.ai.client.validate_autonomous_chat_reply", Mock(return_value=SimpleNamespace(
                passed=True, rendered_text=None, catalog_snapshot_map={}, referenced_skus=[]))),
        ]:
            mocked = patch(target, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def run_chat(self, question, reply, history=None, channel="FANPAGE", handoff=False):
        content = json.dumps(dict(reply_text=reply, need_handoff=handoff, referenced_skus=[]))
        self.provider.return_value = True, {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }, {}
        return self.ai.execute_autonomous_chat_reply(
            Mock(), account_id="fixture", entity_id="conversation", persona_id="sale_1",
            customer_text=question, catalog_adapter=self.adapter, conversation_history=history,
            customer_memory={"channel_type": channel, "sales_facts": {"target": 25000000}},
        )

    def test_draft_on_repeated_budget_question(self):
        for channel in ["ZALO", "FANPAGE", "PERSONAL"]:
            ok, result, _ = self.run_chat("Mình xem máy nhé", "Ngân sách anh bao nhiêu?", channel=channel)
            self.assertTrue(ok)
            self.assertTrue(result["draft_only"])
            payload = json.loads(self.provider.call_args.args[0][1]["content"])
            self.assertEqual(payload["customer_memory"]["channel_type"], channel)
            self.assertIn("target", payload["sales_plan"]["strategy"]["known"])
            audit = self.ai._record_audit_log.call_args.kwargs
            self.assertGreaterEqual(audit["latency_ms"], 0)
            self.assertEqual(audit["attempts"][0]["tokens_in"], 120)
            self.assertEqual(audit["attempts"][0]["tokens_out"], 30)
            self.assertEqual(audit["attempts"][0]["sales_route"], "draft")
            self.assertEqual(audit["attempts"][0]["status"], "quality_retry")
            self.assertEqual(len(audit["attempts"]), 2)
            self.assertEqual(result["quality"]["round"], 2)
        self.assertEqual(self.provider.call_count, 6)

    def test_consent_and_human_requests_skip_model(self):
        for question in ("đừng liên hệ", "cho gặp nhân viên"):
            self.assertFalse(self.run_chat(question, "ok")[0])
        self.provider.assert_not_called()

    def test_explicit_handoff_needs_no_customer_reply(self):
        ok, result, _ = self.run_chat("máy bị lỗi", "", handoff=True)
        self.assertTrue(ok)
        self.assertTrue(result["need_handoff"])
        self.provider.assert_called_once()

    def test_review_rechecks_rewrite(self):
        for second, allowed in [("Em kiểm tra máy theo mức anh đã nêu nhé.", True), ("Máy zin 100%", False)]:
            def response(text):
                return True, {"choices": [{"message": {"content": json.dumps({"reply_text": text})}}]}, {}
            self.provider.side_effect = [response("Ngân sách anh bao nhiêu?"), response(second)]
            ok, result, _ = self.run_chat("Mình xem máy nhé", "")
            self.assertEqual(ok, allowed)
            if allowed:
                self.assertEqual(result["quality"]["route"], "auto")
                self.assertEqual(result["reply_text"], second)
            else:
                self.assertIsNone(result)

    def test_manual_reset_does_not_replay_previous_message(self):
        result = self.ai.execute_autonomous_chat_reply(
            Mock(), account_id="fixture", entity_id="conversation", persona_id="sale_1",
            customer_text="Y7000 2024", catalog_adapter=self.adapter,
            customer_memory={"awaiting_new_turn": True},
        )
        self.assertFalse(result[0])
        self.provider.assert_not_called()

    def test_same_answer_blocked(self):
        text = "Em sẽ kiểm tra đúng mẫu máy giúp mình nhé."
        ok, result, info = self.run_chat("vâng", text, ["[1] SALE CITILAP: " + text])
        self.assertFalse(ok)
        self.assertIsNone(result)
        self.assertIn("BLOCKED_SALES_REVIEW", info)

    def test_corrected_model_without_quote(self):
        ok, result, _ = self.run_chat("Mình thích Y7000 2024", "Em kiểm tra lại đúng Y7000 2024 nhé.",
                                      ["[2] TRỢ LÝ CITILAP: Xin lỗi, em gửi nhầm R7000P"])
        self.assertTrue(ok)
        self.assertFalse(result["draft_only"])
        payload = json.loads(self.provider.call_args.args[0][1]["content"])
        self.assertEqual(payload["sales_plan"]["strategy"]["cue"], "repair")
