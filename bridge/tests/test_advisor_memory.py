"""Operator memory transitions, using isolated database and queue doubles."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.autosale import advisor_memory as store


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.claim = self.db.query.return_value.filter.return_value.update
        self.claim.return_value = 1
        self.marker = SimpleNamespace(note_text="")
        for path, value in [
            ("app.autosale.advisor_memory.boundary", MagicMock(return_value=self.marker)),
            ("app.autosale.advisor_memory.peers", MagicMock(return_value=[SimpleNamespace(id="peer")])),
            ("app.autosale.followups.cancel_followups_for_conversation", MagicMock()),
            ("app.autosale.inbox_pro.clear_conversation_ai_draft", MagicMock()),
        ]:
            manager = patch(path, value)
            manager.start()
            self.addCleanup(manager.stop)
        self.reader = patch("app.autosale.advisor_memory.recall")
        self.read = self.reader.start()
        self.addCleanup(self.reader.stop)
        self.read.return_value = {"target": 24000000, "opt_out": True}

    def test_reset(self):
        store.replace(self.db, "chat", 7, "reset")
        self.assertEqual(json.loads(self.marker.note_text), {"opt_out": True})
        self.db.commit.assert_called_once()

    def test_concurrent_change(self):
        self.claim.return_value = 0
        with self.assertRaises(ValueError):
            store.replace(self.db, "chat", 7, "reset")
        self.read.assert_not_called()
        self.db.commit.assert_not_called()

    def test_untrusted_link(self):
        for source, verified in [("unknown", True), ("peer", False), ("peer", True)]:
            with self.assertRaises(ValueError):
                store.replace(self.db, "chat", 7, "import", source=source, confirmed=verified)
        self.db.commit.assert_not_called()

    def test_confirmed_import(self):
        self.read.side_effect = [{"ceiling": 20000000}, {"target": 30000000, "models": ["t14"], "raw": "skip"}]
        store.replace(self.db, "chat", 7, "import", source="peer", confirmed=True)
        self.assertEqual(json.loads(self.marker.note_text), {"ceiling": 20000000, "models": ["t14"]})

    def test_edit_consent_unchanged(self):
        store.replace(self.db, "chat", 7, "edit", correction="T14, tầm 18tr, tiếp tục tư vấn")
        self.assertEqual(json.loads(self.marker.note_text), {"models": ["t14"], "target": 18000000, "opt_out": True})

    def test_invalid_edit(self):
        with self.assertRaises(ValueError):
            store.replace(self.db, "chat", 7, "edit", correction="chưa biết")
        self.db.commit.assert_not_called()


def test_model_memory_resumes_after_operator_correction(db_session, monkeypatch):
    from datetime import timedelta

    from app.autosale.inbox_pro import build_conversation_history_with_profile, build_living_customer_memory
    from app.brain.customer_profiles import record_ai_consultation_thought
    from app.config import settings
    from app.core.models import Conversation, Message, utcnow

    db = db_session
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(store, "recall", MagicMock(side_effect=AssertionError("heuristic memory")))
    monkeypatch.setattr(store, "memory", MagicMock(side_effect=AssertionError("heuristic edit")))
    conv = Conversation(id="ctx", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="chat")
    db.add(conv)
    db.flush()

    def add_turn(mid, content, timestamp):
        msg = Message(id=mid, account_id=conv.account_id, channel_type=conv.channel_type, conversation_id=conv.id,
                      sender_origin="CUSTOMER", external_msg_id=mid, content_text=content, created_at=timestamp)
        db.add(msg)
        db.commit()
        return msg

    old = add_turn("old", "Y7000", utcnow() - timedelta(minutes=1))
    record_ai_consultation_thought(db, conversation_id=conv.id, updated_context="Y7000", thought_summary="Y7000")
    note = "Khách chuyển sang máy cho mẹ, cần bàn phím dễ đọc."
    store.replace(db, conv.id, conv.context_version, "edit", correction=note)
    prior = build_living_customer_memory(db, conv)
    assert not prior["awaiting_new_turn"] and prior["living_conversation_context"] == "Y7000"
    assert prior["owner_preferences"]["instruction"] == note
    new = add_turn("new", "Có mẫu nào sáng phím không?", utcnow() + timedelta(seconds=1))
    record_ai_consultation_thought(db, conversation_id=conv.id, updated_context="Ưu tiên đèn bàn phím.")
    current = build_living_customer_memory(db, conv)
    assert not current["awaiting_new_turn"]
    assert current["living_conversation_context"] == "Ưu tiên đèn bàn phím."
    history = build_conversation_history_with_profile(db, conv.id, [new, old], include_profile=False)
    assert [line.partition(" KHÁCH: ")[2] for line in history] == [old.content_text, new.content_text]
