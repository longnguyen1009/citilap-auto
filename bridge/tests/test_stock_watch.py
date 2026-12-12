"""No-network tests using the real Sales Brain and controlled DB/catalog doubles."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.autosale import stock_watch as watch
from app.sales_insights import watch_key


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.conv = SimpleNamespace(id="A", channel_type="FANPAGE", lead_outcome="QUALIFIED",
                                    customer_name="Test", account_id="store", context_version=7, sync_state="READY")
        self.account = SimpleNamespace(status="ACTIVE", stop_flag=False)
        self.db.get.side_effect = lambda model, key, **kw: self.conv if key == "A" else self.account
        self.db.query.return_value.filter.return_value.update.return_value = 1
        self.db.query.return_value.filter.return_value.with_for_update.return_value.first.return_value = None
        self.msg = SimpleNamespace(id="m", content_text="Y7000 2024 khi nào có hàng báo mình nhé")
        self.facts = dict(models=["y7000 2024"], target=25000000)
        self.tag = SimpleNamespace(id=watch_key("A", "m", self.facts), tag_key=watch.WATCH)
        self.item = SimpleNamespace(sku="Y", model_name="Legion 5 2024 Y7000", status="CON_HANG",
                                    price_vnd=24500000, specs_summary="i7-13650HX/24/512/4060/FHD 144Hz")
        self.item.commercial_fingerprint = lambda: {k: v for k, v in vars(self.item).items() if not callable(v)}
        self.snap = SimpleNamespace(items_by_sku={"Y": self.item})
        self.adapter = MagicMock()
        self.adapter.prepare_snapshot.return_value = self.snap
        self.adapter.is_stale.return_value = False
        for name, result in [("recent_request", self.msg), ("recall", self.facts), ("tag_for", self.tag),
                             ("is_stop_all_enabled", False)]:
            mocked = patch.object(watch, name, return_value=result)
            mocked.start()
            self.addCleanup(mocked.stop)
        saved = patch("app.autosale.inbox_pro.save_conversation_ai_draft")
        self.save = saved.start()
        self.addCleanup(saved.stop)

    def preview(self):
        key, plan, item = watch.match(self.db, self.conv, self.snap, self.tag)
        self.assertEqual(key, self.tag.id)
        return watch.offer(self.conv, plan, item)

    def test_preview_no_send_and_once(self):
        preview = self.preview()
        self.assertIn("24.500.000đ", preview["draft"])
        self.save.assert_not_called()
        watch.update_watch(self.db, self.adapter, "A", 7, "draft", preview["signature"])
        self.save.assert_called_once()
        self.assertEqual(self.tag.tag_key, watch.DONE)
        with self.assertRaises(ValueError):
            watch.update_watch(self.db, self.adapter, "A", 7, "draft", preview["signature"])
        self.save.assert_called_once()
        self.db.add.assert_not_called()

    def test_wrong_edition_price_and_stock(self):
        for field, value in [("model_name", "Y7000 2025"), ("price_vnd", 27000000),
                             ("status", "SAP_VE"), ("status", "DAT_COC")]:
            original = getattr(self.item, field)
            setattr(self.item, field, value)
            self.assertIsNone(watch.match(self.db, self.conv, self.snap, self.tag)[2])
            setattr(self.item, field, original)

    def test_revalidate_on_click(self):
        sig = self.preview()["signature"]
        for obj, field, value in [(self.item, "price_vnd", 24000000), (self.msg, "id", "later"),
                                  (self.account, "stop_flag", True), (self.conv, "lead_outcome", "LOST")]:
            original = getattr(obj, field)
            setattr(obj, field, value)
            with self.assertRaises(ValueError):
                watch.update_watch(self.db, self.adapter, "A", 7, "draft", sig)
            setattr(obj, field, original)
        self.adapter.is_stale.return_value = True
        with self.assertRaises(ValueError):
            watch.update_watch(self.db, self.adapter, "A", 7, "draft", sig)
        self.save.assert_not_called()

    def test_request_registration_and_stop_all(self):
        with patch.object(watch, "tag_for", return_value=None), patch.object(watch, "Tag", SimpleNamespace):
            with self.assertRaises(ValueError):
                watch.update_watch(self.db, self.adapter, "A", 7, "watch")
            self.item.status = "SAP_VE"
            watch.update_watch(self.db, self.adapter, "A", 7, "watch")
            self.assertEqual(self.db.add.call_args.args[0].tag_key, watch.WATCH)
        with patch.object(watch, "is_stop_all_enabled", return_value=True):
            with self.assertRaises(ValueError):
                watch.update_watch(self.db, self.adapter, "A", 7, "draft", "x")
            self.assertEqual(watch.alerts(self.db, self.adapter)["items"], [])
            watch.update_watch(self.db, self.adapter, "A", 7, "cancel")
            self.db.delete.assert_called_once_with(self.tag)
        self.save.assert_not_called()

    def test_preserve_existing_draft(self):
        self.db.query.return_value.filter.return_value.with_for_update.return_value.first.return_value = (
            SimpleNamespace(ai_draft_text="Existing"))
        with self.assertRaises(ValueError):
            watch.update_watch(self.db, self.adapter, "A", 7, "draft", self.preview()["signature"])
        self.save.assert_not_called()
