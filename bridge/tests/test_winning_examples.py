"""Review state transitions without real customer conversations or a live AI provider."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.autosale import sales_report as report
from app.sales_insights import digest


class ReportTests(unittest.TestCase):
    def test_mixed_and_missing_data(self):
        db = MagicMock()
        examples, logs, senders, threads, values = [MagicMock() for _ in range(5)]
        examples.filter.return_value.order_by.return_value.all.return_value = []
        logs.filter.return_value.all.return_value = []
        senders.join.return_value.filter.return_value.distinct.return_value = [
            ("a", "AI"), ("a", "HUMAN_CHATWOOT"), ("b", "AI")]
        threads.filter.return_value = [("a", "WON"), ("b", "LOST"), ("c", "QUALIFIED")]
        values.filter.return_value = [(0,), (12500000,)]
        db.query.side_effect = [examples, logs, senders, threads, values]
        usage = SimpleNamespace(tokens_in_known=1000000, tokens_out_known=0, known_usage_count=1,
                                missing_usage_count=1)
        with patch.object(report, "candidates", return_value=[]), patch(
            "app.core.kpi.summarize_ai_token_usage", return_value=usage
        ), patch("app.core.kpi.REF_USD_PER_1M_IN", 0.3), patch("app.core.kpi.REF_USD_PER_1M_OUT", 1.2), patch(
            "app.core.kpi.VND_PER_USD", 25500
        ):
            data = report.report(db, report.utcnow())
        self.assertEqual(data["won_deals"], 2)
        self.assertEqual(data["valued"], 1)
        self.assertEqual(data["revenue"], 12500000)
        self.assertEqual(data["groups"]["AI và Sale"]["won"], 1)
        self.assertEqual(data["groups"]["Chỉ AI"]["lost"], 1)
        self.assertEqual(data["groups"]["Chưa rõ người trả lời"]["pending"], 1)
        self.assertEqual(data["ai"]["cost"], 7650)
        self.assertEqual(data["ai"]["missing"], 1)


class WinningExamples(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.get.return_value = None
        self.key = "won47_" + digest("question", "answer")
        candidate = {"key": self.key, "question": "Có thể xem video không?",
                     "answer": "Dạ em nhờ kỹ thuật quay chi tiết phần mình quan tâm nhé."}
        source = patch.object(report, "candidates", return_value=[candidate])
        self.samples = source.start()
        self.addCleanup(source.stop)
        model = patch.object(report, "KBExample", SimpleNamespace)
        model.start()
        self.addCleanup(model.stop)
        vector = patch("app.autosale.semantic_memory._build_sparse_vector", return_value={"test": 1})
        vector.start()
        self.addCleanup(vector.stop)

    def test_approve_revoke(self):
        self.assertTrue(report.moderate(self.db, self.key, "approve"))
        example = self.db.add.call_args.args[0]
        self.assertTrue(example.is_approved)
        self.assertEqual(example.category, report.CATEGORY)
        self.db.get.return_value = example
        self.assertFalse(report.moderate(self.db, self.key, "approve"))
        self.assertTrue(report.moderate(self.db, self.key, "revoke"))
        self.assertFalse(example.is_approved)
        self.assertFalse(example.sale_answer)
        self.assertEqual(example.embedding_json, "{}")

    def test_dismiss_excludes_original(self):
        self.assertTrue(report.moderate(self.db, self.key, "dismiss"))
        sample = self.db.add.call_args.args[0]
        self.assertFalse(sample.customer_question or sample.sale_answer or sample.is_approved)

    def test_unknown_and_stale_keys(self):
        self.samples.return_value = []
        self.assertFalse(report.moderate(self.db, self.key, "approve"))
        self.assertFalse(report.moderate(self.db, "other", "revoke"))
        self.db.commit.assert_not_called()

    def test_no_unrelated_revocation(self):
        self.db.get.return_value = SimpleNamespace(category="OTHER", is_approved=True)
        self.assertFalse(report.moderate(self.db, self.key, "revoke"))
        self.db.commit.assert_not_called()
