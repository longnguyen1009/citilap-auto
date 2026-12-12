"""Regression cases for verified product matching, preference memory and next actions."""
import importlib.util
import unittest
from pathlib import Path

from app.laptop_advisor import hardware, preference_snapshot

spec = importlib.util.spec_from_file_location("brain44", Path(__file__).parents[1] / "app/brain/sales_brain.py")
assert spec and spec.loader
brain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(brain)

A = dict(sku="a", model="Legion 5 2024 Y7000", specs="i7-13650HX/24/512/4060/FHD 144Hz",
         price_vnd=25000000, status="CON_HANG")
B = dict(sku="b", model="ThinkPad T14 Gen 3", specs="i5-1240P/16/1T/FHD 60Hz",
         price_vnd=17000000, status="CON_HANG")
C = dict(A, sku="c", specs="i7-13650HX/32/1TB/4060/2.5K 165Hz", price_vnd=27000000)


def plan(*turns):
    return brain.plan(brain.memory(turns), turns[-1], [A, B, C])


class LaptopExpert(unittest.TestCase):
    def test_compact(self):
        data = hardware(A)
        self.assertEqual(data["gpu"], "RTX4060")
        self.assertEqual(data["ssd"], "512GB")
        self.assertEqual(data["ram"], "24GB")
        self.assertEqual(data["hz"], "144HZ")
        self.assertEqual(hardware(B)["ssd"], "1TB")
        for key in ("tgp", "vram", "mux", "upgrade", "battery"):
            self.assertNotIn(key, data)

    def test_ambiguous(self):
        self.assertNotIn("gpu", hardware(dict(specs="RTX 4050 hoặc RTX 4060")))
        self.assertNotIn("ram", hardware(dict(specs="VRAM 8GB")))
        self.assertNotIn("ram", hardware(dict(specs="RAM 16GB hoặc RAM 32GB")))

    def test_config(self):
        ctx = plan("Y7000 2024, cần RAM tối thiểu 32GB và RTX 4060", "còn không?")
        self.assertEqual([x["sku"] for x in ctx["shortlist"]], ["c"])
        self.assertEqual(brain.review(ctx, "Y7000 2024", [A])["route"], "handoff")
        self.assertFalse(plan("cần RTX 4070")["shortlist"])
        self.assertFalse(plan("cần RAM 32GB", "tối đa 25 triệu")["shortlist"])
        self.assertFalse(plan("cần SSD 2TB")["shortlist"])

    def test_textual_specs(self):
        evidence = hardware(dict(specs="RAM 32GB SSD 1T RTX 4060 TGP 115W VRAM 8GB 100% sRGB"))
        self.assertEqual(evidence["ssd"], "1TB")
        self.assertEqual(evidence["ram"], "32GB")
        self.assertEqual(hardware(dict(specs="16GB RAM / 512GB SSD"))["ssd"], "512GB")
        self.assertEqual(evidence["vram"], "8GB")
        self.assertEqual(evidence["tgp"], "115W")
        self.assertEqual(evidence["srgb"], "100%")
        self.assertEqual(hardware(dict(specs="i7 13650HX"))["cpu"], hardware(A)["cpu"])

    def test_inquiry_not_requirement(self):
        self.assertNotIn("requirements", plan("cần RAM 32GB không?")["facts"])
        self.assertNotIn("requirements", plan("cần RTX 4060", "không cần RTX nữa")["facts"])

    def test_unverified(self):
        for claim in ("RAM 32GB", "TGP 140W", "VRAM 8GB", "100% sRGB", "SSD 1TB", "2.1kg", "màn 2.5K"):
            self.assertEqual(brain.review(plan("Y7000"), claim, [A])["route"], "handoff", claim)
        for claim in ("Máy có MUX", "Máy nâng cấp được", "Game này chạy 120 FPS"):
            self.assertNotEqual(brain.review(plan("Y7000"), claim, [A])["route"], "auto")
        self.assertEqual(brain.review(plan("Y7000"), "RAM 24GB, SSD 512GB", [A])["route"], "auto")

    def test_compare(self):
        ctx = plan("so sánh Y7000 2024 và T14 gen 3", "tầm 26tr", "so sánh giúp mình")
        pair = ctx["advisor"]["comparison"]
        self.assertEqual({pair["first"], pair["second"]}, {"a", "b"})
        self.assertEqual(abs(pair["difference_vnd"]), 8000000)
        self.assertIn("RAM", pair["differences"])
        self.assertEqual(brain.review(ctx, "T14 RAM 24GB; Y7000 RAM 16GB", [A, B])["route"], "handoff")

    def test_applications(self):
        for task, key in [("học máy", "ml"), ("Docker", "code"), ("dựng video", "video"),
                          ("AutoCAD", "design"), ("chơi game", "gaming"), ("Excel", "office")]:
            ctx = plan(task)
            self.assertIn(key, ctx["facts"]["needs"])
            self.assertTrue(ctx["advisor"]["guidance"])
        self.assertIn("VRAM", plan("chạy LLM")["advisor"]["options"][0]["verify"])


class LongMemoryAndClosing(unittest.TestCase):
    def test_return_after_120(self):
        ctx = plan("Y7000 2024", "tầm 25tr", *(["dạ"] * 150), "con hôm trước còn không?")
        self.assertEqual(ctx["facts"]["target"], 25000000)
        self.assertEqual(ctx["shortlist"][0]["sku"], "a")

    def test_corrections(self):
        ctx = plan("Y7000 2024", "tối đa 25 triệu", "đổi sang T14 gen 3", "bỏ ngân sách")
        self.assertNotIn("ceiling", ctx["facts"])
        self.assertEqual(ctx["facts"]["models"], ["t14 gen3"])
        ctx = plan("tầm 25tr", "đừng nhắn nữa", "bắt đầu lại")
        self.assertTrue(ctx["facts"]["opt_out"])
        self.assertNotIn("target", ctx["facts"])

    def test_private_fields(self):
        data = preference_snapshot({"target": 25000000, "opt_out": True, "raw": "private", "last_request": "private"})
        self.assertEqual(data, {"target": 25000000})

    def test_actions(self):
        for turn, signal in [("chốt đơn", "Sale"), ("ship COD", "nhận"), ("qua shop", "hẹn"),
                             ("để mình cân nhắc", "cân nhắc"), ("máy lỗi", "hỗ trợ")]:
            ctx = plan("tầm 25tr", turn)
            self.assertIn(signal, ctx["advisor"]["move"])
        self.assertEqual(brain.review(plan("chốt đơn"), "Đã giữ máy", [A])["route"], "handoff")
