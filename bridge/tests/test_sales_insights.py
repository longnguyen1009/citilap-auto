"""Pure sales analytics and explicit stock-notification consent scenarios."""
import json
import unittest
from types import SimpleNamespace

from app.sales_insights import (
    cohort, eligible_request, human_pairs, performance, safe_example, stock_request, watch_key, within_budget,
)


class Insights(unittest.TestCase):
    def test_customer_request(self):
        for text in ("Khi nào có hàng báo mình nhé", "Có máy nhắn cho anh", "Hàng về báo lại em nha",
                     "Y7000 2024 về báo anh", "nhắn mình khi máy về", "co hang bao em"):
            self.assertTrue(stock_request(text), text)
        for text in ("có hàng không", "báo giá giúp anh", "đừng báo em khi máy về", "có hàng chưa",
                     "hàng về không cần báo anh", "ship cho mình", "có hàng báo giá anh nhé"):
            self.assertFalse(stock_request(text), text)

    def test_no_ambiguous_or_closed(self):
        request = "có hàng báo em"
        facts = {"models": ["y7000 2024"]}
        self.assertTrue(eligible_request(facts, request, "QUALIFIED"))
        for extra in [{"opt_out": True}, {"models": []}, {"models": ["a", "b"]}, {"repair": True}]:
            self.assertFalse(eligible_request({**facts, **extra}, request, "QUALIFIED"))
        for outcome in ["WON", "LOST"]:
            self.assertFalse(eligible_request(facts, request, outcome))

    def test_budget_and_binding(self):
        facts = {"models": ["y7000 2024"], "target": 25000000, "ceiling": 27000000}
        self.assertTrue(within_budget(facts, 25000000))
        self.assertFalse(within_budget(facts, 26000000))
        self.assertFalse(within_budget(facts, 0))
        token = watch_key("a", "1", facts)
        self.assertNotEqual(token, watch_key("a", "2", facts))
        self.assertNotEqual(token, watch_key("a", "1", dict(facts, target=24000000)))
        self.assertNotEqual(token, watch_key("b", "1", facts))

    def test_direct_replies(self):
        q, a = "Shop có hỗ trợ quay video không?", "Em nhờ kỹ thuật quay video kiểm tra máy cho mình nhé."
        turns = [("CUSTOMER", q), ("HUMAN_CHATWOOT", a)]
        self.assertEqual(list(human_pairs(turns)), [(q, a)])
        self.assertFalse(list(human_pairs([turns[0], ("AI", a), turns[1]])))
        self.assertFalse(list(human_pairs([turns[0], ("HUMAN_CHATWOOT", "[NHÁP] " + a)])))
        self.assertTrue(safe_example(q, a))
        for value in ["giá 25tr", "https://example.test", "giảm giá cho anh", "đã giữ máy", "email@example.test"]:
            self.assertFalse(safe_example(q, value))

    def test_sender_cohorts(self):
        self.assertEqual(cohort(["AI", "CUSTOMER"]), "Chỉ AI")
        self.assertEqual(cohort(["HUMAN_CHATWOOT"]), "Chỉ Sale")
        self.assertEqual(cohort(["HUMAN_CHATWOOT", "AI"]), "AI và Sale")
        self.assertEqual(cohort(["UNKNOWN_OUTGOING"]), "Chưa rõ người trả lời")

    def test_audit_metrics(self):
        def log(data, ms, result="SUCCEEDED"):
            return SimpleNamespace(details_json=data, latency_ms=ms, result=result)
        runs = [log(json.dumps({"attempts": [
            {"sales_route": "draft", "sales_score": 80, "status": "quality_retry"},
            {"sales_route": "auto", "sales_score": 100}]}), 2000),
            log(json.dumps({"attempts": [{"sales_route": "handoff", "sales_score": 0}]}), 1000, "FAILED:x"),
            log(json.dumps({"attempts": [{"sales_route": "draft"}]}), None),
            log("bad data", None)]
        result = performance(runs)
        self.assertEqual(result["runs"], 4)
        self.assertEqual(result["draft"], 1)
        self.assertEqual(result["retries"], 1)
        self.assertEqual(result["graded"], 2)
        self.assertEqual(result["score"], 50)
        self.assertEqual(result["latency"], 1500)
        self.assertEqual(result["failures"], 1)
        self.assertIsNone(performance([])["score"])
