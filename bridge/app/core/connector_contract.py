"""Typed v1 wire contract for the existing Zalo relay, with no transport or session storage."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

Generation = Annotated[StrictInt, Field(ge=1)]
Uin = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,23}$")]


def relay_worker_prefix(user_id: str, session_id: str | None, uin: str) -> str:
    """Opaque identity prefix. A nonce appended by Bridge identifies one lease."""
    identity = json.dumps([user_id, session_id, uin], separators=(",", ":"))
    return f"desk_relay:{hashlib.sha256(identity.encode()).hexdigest()[:32]}:"


ReactionIcon = Literal["👍", "❤️", "😆", "😮", "😢", "😠", "clear"]


class RelayReaction(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    message_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    client_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    icon: ReactionIcon


class RelayLeaseCommand(BaseModel):
    """Bridge-issued authoritative target and fencing generations, not a UI command."""

    model_config = ConfigDict(strict=True, extra="forbid")
    task_id: str = Field(min_length=1, max_length=80)
    conversation_id: str = Field(min_length=1, max_length=64)
    account_id: str = Field(min_length=1, max_length=64)
    uin: Uin
    raw_thread_id: str = Field(min_length=1, max_length=128)
    is_group: bool
    text: str
    attachments: list[dict[str, Any]]
    reaction: RelayReaction | None = None
    worker_id: str = Field(pattern=r"^desk_relay:[0-9a-f]{32}:[0-9a-f]{32}$")
    task_lease_generation: Generation
    account_lock_generation: Generation

    @model_validator(mode="after")
    def validate_nonempty_payload(self):
        if self.reaction is not None:
            if self.text or self.attachments or not re.fullmatch(r"[1-9][0-9]{0,23}", self.raw_thread_id):
                raise ValueError("Invalid reaction command")
        elif not self.text.strip() and not self.attachments:
            raise ValueError("Relay command payload is empty")
        return self

    def matches_connection(self, *, account_id: str, uin: str, worker_prefix: str) -> bool:
        return (
            self.account_id == account_id and self.uin == uin
            and self.worker_id.startswith(worker_prefix)
            and re.fullmatch(r"[0-9a-f]{32}", self.worker_id.removeprefix(worker_prefix)) is not None
        )


class RelayReceipt(BaseModel):
    """Existing complete request shape; scope/identity still verified at Bridge."""

    uin: str = Field(min_length=1, max_length=32)
    task_id: str = Field(min_length=1, max_length=80)
    task_lease_generation: Generation
    account_lock_generation: Generation
    outcome: Literal["SUCCEEDED", "FAILED", "UNCERTAIN"]
    external_msg_id: str = Field(default="", max_length=128)
    error_message: str = Field(default="", max_length=240)
