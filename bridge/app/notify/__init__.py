"""Telegram Lead & Alert Radar Notification Module (F3 / D-11)."""
from __future__ import annotations

import httpx

from app.config import settings


class TelegramNotifier:
    """Sends instant notifications to shop owner's Telegram for high-score leads, customer replies, checkpoints, and canary errors."""

    def __init__(self, bot_token: str | None = None, chat_id: str | None = None):
        self._explicit_bot_token = bot_token
        self._explicit_chat_id = chat_id
        self.sent_messages: list[str] = []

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

    def send_alert(self, title: str, body: str, link: str | None = None) -> bool:
        msg = f"🔔 *[CitiLap Auto] {title}*\n{body}"
        if link:
            msg += f"\n🔗 {link}"
        self.sent_messages.append(msg)

        token = (self.bot_token or "").strip()
        chat = (self.chat_id or "").strip()
        if not token or not chat:
            return True

        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(
                    url,
                    json={
                        "chat_id": chat,
                        "text": msg,
                        "parse_mode": "Markdown",
                    },
                )
                return resp.status_code == 200
        except Exception:
            return False


notifier = TelegramNotifier()
