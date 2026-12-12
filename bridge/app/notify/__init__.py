"""Telegram Lead & Alert Radar Notification Module (F3 / D-11 + Javis OS Interactive Tap Buttons)."""
from __future__ import annotations

from typing import Any

import httpx

from app.config import settings


class TelegramNotifier:
    """Sends instant notifications and interactive approval tap buttons to shop owner's Telegram."""

    def __init__(self, bot_token: str | None = None, chat_id: str | None = None):
        self._explicit_bot_token = bot_token
        self._explicit_chat_id = chat_id
        self.sent_messages: list[str] = []
        self.sent_payloads: list[dict[str, Any]] = []

    @property
    def bot_token(self) -> str:
        if self._explicit_bot_token is not None:
            return self._explicit_bot_token
        return settings.telegram_bot_token

    @bot_token.setter
    def bot_token(self, value: str | None) -> None:
        self._explicit_bot_token = value

    @property
    def chat_id(self) -> str:
        if self._explicit_chat_id is not None:
            return self._explicit_chat_id
        return settings.telegram_chat_id

    @chat_id.setter
    def chat_id(self, value: str | None) -> None:
        self._explicit_chat_id = value

    def send_alert(
        self,
        title: str,
        body: str,
        link: str | None = None,
        inline_buttons: list[list[dict[str, str]]] | None = None,
    ) -> bool:
        msg = f"🔔 *[CitiLap Auto] {title}*\n{body}"
        if link:
            msg += f"\n🔗 {link}"
        self.sent_messages.append(msg)

        payload: dict[str, Any] = {
            "chat_id": (self.chat_id or "").strip(),
            "text": msg,
            "parse_mode": "Markdown",
        }
        if inline_buttons:
            payload["reply_markup"] = {"inline_keyboard": inline_buttons}
        self.sent_payloads.append(payload)

        token = (self.bot_token or "").strip()
        chat = (self.chat_id or "").strip()
        if not token or not chat:
            return True

        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(url, json=payload)
                return resp.status_code == 200
        except Exception:
            return False

    def send_decision_approval_prompt(
        self,
        *,
        decision_id: str,
        tool_name: str,
        summary: str,
    ) -> bool:
        """Send an AI Director PROPOSED action with 1-tap Approve / Reject Telegram buttons (Javis OS #2229)."""
        buttons = [
            [
                {"text": "✅ Duyệt chạy ngay", "callback_data": f"director:approve:{decision_id}"},
                {"text": "❌ Bỏ qua", "callback_data": f"director:reject:{decision_id}"},
            ]
        ]
        clean_summary = (summary or "").strip()[:300]
        return self.send_alert(
            title=f"AI Giám đốc đề xuất: {tool_name}",
            body=f"Mã: `{decision_id}`\n{clean_summary}\n\nBấm nút bên dưới để duyệt hoặc bỏ qua ngay trên Telegram.",
            inline_buttons=buttons,
        )

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        token = (self.bot_token or "").strip()
        if not token or not callback_query_id:
            return True
        try:
            url = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(
                    url,
                    json={"callback_query_id": callback_query_id, "text": (text or "")[:180]},
                )
                return resp.status_code == 200
        except Exception:
            return False


notifier = TelegramNotifier()
