"""Run without services via python -m unittest discover -s tests -p test_sales_brain.py."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("sales_brain", Path(__file__).parents[1] / "app/brain/sales_brain.py")
assert spec and spec.loader
brain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(brain)

Y = {"sku": "2360", "model": "Legion 5 2024 Y7000", "price_vnd": 28160000,
     "specs": "i7-13650HX/24/512/4060/FHD 144Hz"}
R = {"sku": "1972", "model": "Legion 5 2021 R7000P", "price_vnd": 18060000}
T = {"sku": "t14", "model": "ThinkPad T14 Gen 3", "price_vnd": 16500000}
FP = {"model_name": Y["model"], "specs_summary": Y["specs"], "price_vnd": Y["price_vnd"], "status": "CON_HANG"}


def context(*turns):
    return brain.plan(brain.memory(list(turns)), turns[-1], [R, T, Y])


class SalesBrainTests(unittest.TestCase):
    def test_returning_customer(self):
        c = context("Y7000 2024 còn ko ạ", "tầm 25tr nhé", "Con hôm trước còn không?")
        self.assertEqual(c["facts"], {"models": ["y7000 2024"], "target": 25000000})
        self.assertEqual(c["shortlist"], [{"sku": "2360", "fits": [], "delta_vnd": 3160000}])

    def test_no_substitution(self):
        c = context("Y7000 2024", "tối đa 25 triệu")
        self.assertFalse(c["shortlist"])
        self.assertEqual(brain.review(c, "Dạ có", [R])["route"], "handoff")
        self.assertEqual(brain.review(c, "Y7000 2024", [FP])["route"], "handoff")

    def test_correction(self):
        c = context("Y7000 2024", "Đổi sang ThinkPad T14 Gen 3", "tầm 16tr5")
        self.assertEqual(c["facts"]["target"], 16500000)
        self.assertEqual(c["shortlist"][0]["sku"], "t14")

    def test_money_sources(self):
        c = context("tầm 25tr", "bên khác báo giá 24tr", "trả trước 5tr", "SĐT [đã ẩn]")
        self.assertEqual(c["facts"], {"target": 25000000, "last_concern": "Giá hoặc so sánh nơi bán"})

    def test_ceiling(self):
        c = context("Tầm 22,5tr", "tối đa 25tr")
        self.assertEqual(c["facts"], {"target": 22500000, "ceiling": 25000000})
        self.assertNotIn("2360", [s["sku"] for s in c["shortlist"]])
        self.assertEqual(context("tối đa 25tr", "có thể lên 27tr")["facts"], {"target": 27000000})

    def test_generation(self):
        self.assertFalse(context("T14 gen 2")["shortlist"])
        self.assertFalse(context("Y7000P 2024")["shortlist"])
        self.assertFalse(context("y7000 2024", "đời 2023 nhé")["shortlist"])

    def test_opt_out(self):
        self.assertEqual(context("đừng nhắn nữa", "ok")["intent_hint"], "stop")
        self.assertNotEqual(context("đừng nhắn nữa", "tiếp tục tư vấn")["intent_hint"], "stop")

    def test_persona(self):
        self.assertEqual(context("TGP bao nhiêu?")["style"], "technical")
        self.assertEqual(context("học văn phòng")["shortlist"][0]["sku"], "t14")
        self.assertNotIn("gaming", context("không chơi game")["facts"]["needs"])

    def test_needs_across_turns(self):
        prior = brain.memory(["làm văn phòng", "chơi game"])
        facts = brain.memory(["không chơi game nữa", "chỉ cần RAM 16GB", "chị cần SSD 512GB"], prior)
        self.assertEqual(prior["needs"], ["office", "gaming"])
        self.assertEqual(facts["needs"], ["office"])
        self.assertEqual(brain.memory(["chỉ dùng lập trình"], prior)["needs"], ["code"])
        self.assertEqual(brain.reply_context_error("SSD bao nhiêu?", facts, "unknown"), "REPEATED_QUESTION:ssd")
        self.assertIsNone(brain.reply_context_error("Không cần đặt cọc.", facts, "browse"))
        self.assertIsNone(brain.reply_context_error("Ngân sách vẫn là 18 triệu?", {"target": 18000000}, "buy"))

    def test_intents(self):
        for text, expected in [
            ("chỉ tham khảo giá", "browse"), ("mình muốn mua máy này", "close"),
            ("chưa muốn mua", "pause"), ("không lấy máy này", "pause"),
            ("nếu muốn mua thì giá bao nhiêu?", "price"), ("giữ giúp anh", "close"),
            ("cho xin địa chỉ", "visit"), ("bên khác rẻ hơn", "price_objection"),
            ("máy zin không", "trust"), ("để mình suy nghĩ", "pause"), ("chốt nhé", "close"),
            ("cho gặp nhân viên", "human"), ("ship COD?", "delivery"), ("bao nhiêu", "price"),
            ("shop có trả góp?", "finance"), ("so sánh 2 máy", "compare"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(context(text)["intent_hint"], expected)

    def test_v45_routing(self):
        self.assertEqual(sum(brain.WEIGHTS.values()), 100)
        for value, route in [(59, "handoff"), (60, "draft"), (74, "draft"), (75, "draft"),
                             (89, "draft"), (90, "auto"), (100, "auto")]:
            self.assertEqual(brain.quality_route(value, False, False), route)
        self.assertEqual(brain.quality_route(100, True, False), "handoff")
        self.assertEqual(brain.quality_route(100, False, True), "draft")
        self.assertFalse(brain.review(context("trả góp"), "Em kiểm tra giúp nhé.", [])["retryable"])
        self.assertTrue(brain.review(context("giá bao nhiêu"), "Em kiểm tra giúp nhé.", [])["retryable"])
        self.assertTrue(brain.review(context("còn hàng"), "Dạ có", [dict(FP, status="HET_HANG")])["blocked"])

    def test_verified(self):
        c = context("Y7000 2024 còn ko ạ")
        reply = "Dạ sẵn hàng anh ơi! Em còn Legion 5 2024 Y7000 (i7-13650HX / RAM 24GB / SSD 512GB / RTX 4060 / 144Hz) giá 28.160.000đ."
        self.assertEqual(brain.review(c, reply, [FP])["route"], "auto")

    def test_quality_thresholds(self):
        c = context("tầm 25tr", "giá bao nhiêu?")
        self.assertEqual(brain.review(c, "Em kiểm tra nhé.", [])["score"], 80)
        self.assertEqual(brain.review(c, "Em kiểm tra nhé.", [])["route"], "draft")
        self.assertEqual(brain.review(c, "Ngân sách anh bao nhiêu?", [])["route"], "draft")
        self.assertEqual(brain.review(context("tầm 25tr"), "Ngân sách bao nhiêu?", [])["route"], "draft")

    def test_claims(self):
        for text in ["Máy zin 100%", "Máy bảo hành 24 tháng", "Pin 9 tiếng", "RTX 4090", "Màn 240Hz", "Chuyển cọc"]:
            with self.subTest(text=text):
                self.assertEqual(brain.review(context("Y7000 2024"), text, [FP])["route"], "handoff")

    def test_stock(self):
        c = context("còn hàng ko")
        self.assertEqual(brain.review(c, "Dạ sẵn hàng", [])["route"], "handoff")
        self.assertEqual(brain.review(c, "Hết hàng", [])["route"], "handoff")
        self.assertEqual(brain.review(c, "Có sẵn", [{**FP, "status":"SAP_VE"}])["route"], "handoff")

    def test_no_pressure(self):
        c = context("để mình suy nghĩ thêm")
        self.assertEqual(brain.review(c, "Anh chốt ngay nhé?", [])["route"], "draft")
        self.assertEqual(brain.review(c, "Dạ anh cứ cân nhắc nhé.", [])["route"], "auto")

    def test_rejected_machine(self):
        ctx = context("không lấy R7000P 2021", "cho mình xem máy khác")
        self.assertNotIn("1972", [item["sku"] for item in ctx["shortlist"]])
        self.assertEqual(brain.review(ctx, "R7000P 2021", [R])["route"], "handoff")

    def test_request_and_evidence(self):
        state = brain.memory(["máy zin không", "gửi video giúp mình"])
        self.assertIn("last_request", state)
        self.assertIn("last_concern", state)
        self.assertNotIn("last_request", brain.memory(["đã xem video"], state))

    def test_partial_and_unsupported_claims(self):
        ctx = context("con này pin sao shop")
        self.assertEqual(brain.review(ctx, "Pin 8 giờ", [{**FP, "battery_test": "3 giờ"}])["route"], "handoff")
        self.assertEqual(brain.review(ctx, "Pin 3 giờ", [{**FP, "battery_test": "3 giờ"}])["route"], "auto")
        self.assertEqual(brain.review(ctx, "Máy nguyên zin", [])["route"], "handoff")

    def test_commitment(self):
        self.assertEqual(context("chốt phương án 1")["intent_hint"], "close")
        self.assertEqual(brain.review(context("ok"), "Em giữ ngay máy cho anh", [])["route"], "handoff")
