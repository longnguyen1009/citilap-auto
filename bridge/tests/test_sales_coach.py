"""Offline regression tests for coaching and outcome measurement."""
import importlib.util
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def load(name):
    path = Path(__file__).parents[1] / "app" / "brain" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


brain = load("sales_brain")
with patch.dict(sys.modules, {"app.brain.sales_brain": brain}):
    coach = load("sales_coach")


def item(name, price, status="CON_HANG"):
    return SimpleNamespace(sku=name, model_name=name, specs_summary="", price_vnd=price, status=status)


class TestCoach(unittest.TestCase):
    def test_exact_edition_and_hard_limit(self):
        state = brain.memory(["Y7000 2024 còn ko", "tối đa 25tr"])
        stock = [item("R7000P 2021", 18000000), item("Y7000 2025", 24000000),
                 item("Y7000 2024", 27000000), item("Legion Y7000 2024", 24000000, "DAT_COC")]
        self.assertEqual(coach.ranked(state, "còn không", stock)[1], [])
        good = item("Y7000 2024", 24500000)
        self.assertEqual(coach.ranked(state, "còn không", stock + [good])[1], [good])

    def test_no_random_sku(self):
        stock = [item("T14", 16000000)]
        for state in [{}, {"needs": ["gaming"]}, {"target": 16000000, "rejected": ["t14"]}]:
            self.assertFalse(coach.ranked(state, "", stock)[1])
        for outcome in ["WON", "LOST"]:
            self.assertFalse(coach.ranked({"target": 16000000}, "", stock, outcome)[1])

    def test_stop_and_sensitive_context(self):
        for text in ["đừng nhắn nữa", "để mình suy nghĩ", "máy bị lỗi", "gặp nhân viên", "gửi QR"]:
            guide = brain.plan(brain.memory([text]), text, [])
            self.assertEqual(coach.followup_copy(guide, 1), "", text)
        for text in ["chỉ tham khảo thôi", "shop gửi nhầm rồi"]:
            guide = brain.plan(brain.memory([text]), text, [])
            self.assertFalse(coach.followup_copy(guide, 1))
            self.assertFalse(coach.followup_copy(guide, 2))
        guide = brain.plan({}, "máy zin không", [])
        self.assertIn("video", coach.followup_copy(guide, 1))
        self.assertNotEqual(coach.followup_copy(guide, 1), coach.followup_copy(guide, 2))

    def test_only_direct_human_pairs(self):
        for key, (_, question, answer, _) in coach.LESSONS.items():
            pair = [("CUSTOMER", question), ("HUMAN_CHATWOOT", answer)]
            self.assertEqual(coach.observed_patterns(pair * 2), {key})
            self.assertFalse(coach.observed_patterns([pair[0], ("AI", answer), pair[1]]))
            self.assertFalse(coach.observed_patterns([pair[0], ("HUMAN_CHATWOOT", "[NHÁP] " + answer)]))

    def test_win_rate(self):
        self.assertEqual(coach.outcomes(["WON", "LOST", "QUALIFIED", None])["win_rate"], "50,0%")
        self.assertEqual(coach.outcomes([])["win_rate"], "—")

    def test_confirmed_mature_nonoverlapping_windows(self):
        now = datetime(2026, 1, 4, tzinfo=UTC)

        def row(hours, status="sent", receipt="ok"):
            return dict(id="x", at=now-timedelta(hours=hours), status=status, receipt=receipt,
                        replies=[now-timedelta(hours=48)])

        result = coach.engagement([row(72), row(71), row(47), row(23), row(24, "queued"),
                                   row(24, receipt=None)], now)
        self.assertEqual(result, dict(sent=4, measured=2, answered=1, response_rate="50,0%"))
