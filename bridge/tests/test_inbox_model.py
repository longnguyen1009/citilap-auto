"""Explicit Legion requests in customer messages, independent of the AI provider."""
import unittest

from app.content.inbox_model import model_mismatch


class TestInboxModel(unittest.TestCase):
    request = "tầm 25tr nhé, m thích mã Y7000 2024"

    def test_code_and_edition(self):
        for name in ["R7000P 2021", "Y7000 2025", "Y7000P 2024", "Y7000", "T14"]:
            with self.subTest(name=name):
                self.assertTrue(model_mismatch(self.request, "Dạ có hàng", [name]))

    def test_catalog_order(self):
        self.assertFalse(model_mismatch(self.request, "Y7000 2024", ["Legion 5 2024 Y7000"]))
        self.assertFalse(model_mismatch("Y-7000", "y7000 2024", ["Legion 5 Y7000 2024"]))

    def test_wrong_text_even_with_correct_sku(self):
        self.assertTrue(model_mismatch(self.request, "R7000P 2021", ["Y7000 2024"]))
        self.assertTrue(model_mismatch(self.request, "Y7000 2023", []))

    def test_non_product_replies(self):
        self.assertFalse(model_mismatch(self.request, "Em sẽ kiểm tra kho ạ.", []))
        self.assertFalse(model_mismatch("Tư vấn máy chơi game", "R7000P", ["R7000P 2021"]))

    def test_explicit_comparison(self):
        self.assertFalse(model_mismatch("Y7000 2024 hay R7000P 2021", "", ["Y7000 2024", "R7000P 2021"]))
