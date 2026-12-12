"""Offline conversation matrix. Run with unittest, no customer data or provider calls."""
import importlib.util
import unittest
from pathlib import Path


spec = importlib.util.spec_from_file_location("sales_v41", Path(__file__).parents[1] / "app/brain/sales_brain.py")
assert spec and spec.loader
brain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(brain)

Y = dict(model="Legion 5 2024 Y7000", sku="y", price_vnd=26000000, specs="RTX 4060", status="CON_HANG")
R = dict(model="R7000P 2021", sku="r", price_vnd=18000000, specs="RTX 3050", status="CON_HANG")
T = dict(model="ThinkPad T14 Gen 3", sku="t", price_vnd=16000000, specs="i5", status="CON_HANG")


def conversation(*turns, history=None):
    return brain.plan(brain.memory(turns), turns[-1], [R, T, Y], history=history)


# 12 Vietnamese customer signals x 10 distinct preceding contexts.
SIGNALS = [
    ("đừng nhắn nữa", "stop"), ("cho gặp quản lý", "human"),
    ("chỉ tham khảo thôi", "browse"), ("để mình cân nhắc đã", "pause"),
    ("bên khác rẻ hơn", "price_objection"), ("có video test máy không", "trust"),
    ("gửi địa chỉ shop", "visit"), ("có giao hàng không", "delivery"),
    ("shop hỗ trợ trả góp chứ", "finance"), ("so sánh giúp em", "compare"),
    ("máy bị lỗi rồi", "service"), ("chốt đơn nhé", "close"),
]
CONTEXTS = [
    ("Tầm 25tr", ["t", "r", "y"]), ("Tối đa 18tr", ["t", "r"]),
    ("Y7000 2024", ["y"]), ("R7000P 2021", ["r"]), ("T14 gen 3", ["t"]),
    ("T14 gen 2", []), ("không lấy R7000P", ["t", "y"]),
    ("không lấy R7000P, đổi sang Y7000 2024", ["y"]),
    ("mình chọn Y7000 2024, không lấy R7000P", ["y"]), ("dưới 18 triệu", ["t"]),
]


class ConversationMatrix(unittest.TestCase):
    pass


def scenario(prior, allowed, latest, intent):
    def check(self):
        ctx = conversation(prior, latest)
        self.assertEqual(ctx["intent_hint"], intent, (prior, latest))
        expected = [] if intent in ("stop", "human", "service", "pause") else allowed
        self.assertCountEqual([row["sku"] for row in ctx["shortlist"]], expected, (prior, latest))
        if intent in ("stop", "human", "pause", "browse"):
            self.assertEqual(ctx["strategy"]["max_questions"], 0)
            self.assertNotEqual(brain.review(ctx, "Anh chốt ngay nhé?", [])["route"], "auto")
        if intent in ("trust", "service", "finance", "close"):
            self.assertNotEqual(brain.review(ctx, "Em kiểm tra giúp mình ạ.", [])["route"], "auto")
    return check


for i, (prior, allowed) in enumerate(CONTEXTS):
    for latest, intent in SIGNALS:
        setattr(ConversationMatrix, f"test_context_{i}_{intent}", scenario(prior, allowed, latest, intent))


class SafetyAndContext(unittest.TestCase):
    def test_recover_after_wrong_model(self):
        history = ["[1] KHÁCH: Y7000 2024", "[2] TRỢ LÝ CITILAP: Xin lỗi, em gửi nhầm R7000P 2021"]
        ctx = conversation("Y7000 2025", "Y7000 2024", "tầm 25tr nhé, m thích mã Y7000 2024", history=history)
        self.assertEqual(ctx["strategy"]["cue"], "repair")
        self.assertEqual(ctx["facts"]["models"], ["y7000 2024"])
        self.assertEqual(ctx["facts"]["target"], 25000000)
        self.assertEqual(brain.review(ctx, "R7000P giá 18tr", [R])["route"], "handoff")
        self.assertNotEqual(brain.review(ctx, "Y7000 2024 giá 26tr", [Y])["route"], "auto")
        self.assertEqual(brain.review(ctx, "Y7000 2024 giá 26tr, vượt mức anh dự kiến 1tr.", [Y])["route"], "auto")

    def test_no_inferred_facts_from_sale_or_profile(self):
        ctx = conversation("ok", history=["[HỒ SƠ]: gửi nhầm", "[1] KHÁCH: gửi nhầm",
                                          "[2] SALE CITILAP: [NHÁP] gửi nhầm"])
        self.assertEqual(ctx["strategy"]["cue"], "consult")
        self.assertEqual(ctx["facts"], {})

    def test_repair_is_reversible(self):
        self.assertEqual(conversation("shop gửi nhầm rồi", "đúng rồi")["strategy"]["cue"], "consult")
        self.assertEqual(conversation("Y7000", "shop tư vấn nhầm R7000P")["facts"]["models"], ["y7000"])

    def test_corrected_target(self):
        for turn in ["shop gửi nhầm R7000P, mình cần Y7000 2024", "mình cần Y7000 2024, shop gửi nhầm R7000P"]:
            self.assertEqual(conversation(turn)["facts"]["models"], ["y7000 2024"])
        self.assertEqual(conversation("đúng rồi", history=["[1] SALE CITILAP: em gửi nhầm"])["strategy"]["cue"],
                         "consult")

    def test_price_and_spec_integrity(self):
        ctx = conversation("giá bao nhiêu")
        for text, items in [("T14 giá 16tr, giá 19tr", [T]),
                            ("T14 giá 18tr; R7000P giá 16tr", [T, R]),
                            ("T14 giá 18tr, còn R7000P giá 16tr", [T, R]),
                            ("Y7000 giá 26tr RTX 4090", [dict(Y, specs_summary="RTX 4060")])]:
            self.assertEqual(brain.review(ctx, text, items)["route"], "handoff", text)

    def test_explicit_budget_gap(self):
        ctx = conversation("Tầm 25 triệu", "Y7000 2024 giá bao nhiêu")
        response = "Y7000 2024 giá 26tr, cao hơn 1tr so với ngân sách."
        self.assertEqual(brain.review(ctx, response, [Y])["route"], "auto")

    def test_previous_turn_and_repeat(self):
        text = "Anh cần dùng máy cho tác vụ nào ạ?"
        ctx = conversation("chơi game")
        self.assertEqual(brain.review(ctx, text, [], ["[1] SALE CITILAP: " + text])["route"], "handoff")
        self.assertEqual(brain.review(ctx, "Dùng máy làm gì ạ?", [])["route"], "draft")

    def test_consent_and_accents(self):
        for phrase in ["đúng, nhắn đi", "đúng nhắn em nhé", "không nhận được ảnh", "ko nhan duoc ma"]:
            self.assertNotEqual(conversation(phrase)["intent_hint"], "stop", phrase)
        self.assertTrue(conversation("đừng nhắn", "không đồng ý nhận tin")["facts"]["opt_out"])
        for phrase in ["đừng nhắn", "không nhắn nữa", "dung lien he", "ngừng gọi"]:
            self.assertEqual(conversation(phrase, "ok")["intent_hint"], "stop")

    def test_language_level(self):
        self.assertEqual(conversation("TGP bao nhiêu?")["intent_hint"], "consult")
        self.assertEqual(conversation("TGP bao nhiêu?", "em không rành")["style"], "simple")
        self.assertEqual(conversation("phân vân quá")["strategy"]["cue"], "compare")

    def test_incoming_stock(self):
        ctx = brain.plan({}, "còn hàng không", [dict(Y, status="SAP_VE")])
        self.assertFalse(ctx["shortlist"])
        self.assertEqual(brain.review(ctx, "Có sẵn", [dict(Y, status="SAP_VE")])["route"], "handoff")
