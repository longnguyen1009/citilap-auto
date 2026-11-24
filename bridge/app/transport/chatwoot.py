"""Chatwoot REST API Client, Native Webhook Normalizer & HMAC Signature Verifier."""
from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.core.models import Account, ChannelType


def verify_webhook_hmac_signature(
    *,
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
    timestamp_header: str | None = None,
    max_skew_seconds: int = 300,
    require_timestamp: bool = True,
) -> tuple[bool, str]:
    """
    07-operations-and-budget.md §3 & NFR-01:
    Verify HMAC-SHA256 signature over raw request bytes with timestamp replay protection.
    """
    if not secret or not secret.strip():
        return False, "MISSING_WEBHOOK_SECRET"
    if not signature_header or not signature_header.strip():
        return False, "MISSING_SIGNATURE_HEADER"

    if require_timestamp and (not timestamp_header or not timestamp_header.strip()):
        return False, "MISSING_TIMESTAMP_HEADER"

    signed_payload = raw_body
    if timestamp_header is not None and timestamp_header.strip():
        ts_str = timestamp_header.strip()
        try:
            ts = int(ts_str)
            now = int(time.time())
            if abs(now - ts) > max_skew_seconds:
                return False, f"WEBHOOK_TIMESTAMP_REPLAY_REJECTED:skew={abs(now - ts)}s"
        except ValueError:
            return False, "INVALID_TIMESTAMP_HEADER"
        signed_payload = f"{ts_str}.".encode("utf-8") + raw_body

    sig = signature_header.strip()
    if sig.startswith("sha256="):
        sig = sig[len("sha256=") :]

    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False, "INVALID_HMAC_SIGNATURE"

    return True, "OK"


def verify_chatwoot_shared_token(
    *,
    provided_token: str | None,
    secret: str,
) -> tuple[bool, str]:
    """
    Explicit compatibility verifier for Chatwoot v3.14.0 (which has no native HMAC webhook header).
    Validates a high-entropy shared secret passed via URL query parameter (`?webhook_token=...`)
    using constant-time comparison. Fails closed when secret or token is missing.
    """
    if not secret or not secret.strip():
        return False, "MISSING_WEBHOOK_SECRET"
    if not provided_token or not provided_token.strip():
        return False, "MISSING_WEBHOOK_TOKEN"
    if not hmac.compare_digest(secret.strip(), provided_token.strip()):
        return False, "INVALID_WEBHOOK_TOKEN"
    return True, "OK"


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def normalize_native_chatwoot_webhook(
    raw_payload: dict[str, Any],
    db: Session,
) -> tuple[str, dict[str, Any] | None]:
    """
    Normalize a native Chatwoot v3.14 / v4.x webhook JSON payload into Bridge's canonical
    `ChatwootWebhookPayload` dictionary.

    Returns `(status, normalized_dict)`:
    - `("ALREADY_CANONICAL", raw_payload)` when caller already sent Bridge's canonical format.
    - `("IGNORED_EVENT:...", None)` for non-`message_created` or activity events.
    - `("UNMAPPED_INBOX", None)` when Chatwoot's `inbox_id` does not match any `Account.chatwoot_inbox_id`.
    - `("NORMALIZED", dict)` when mapped cleanly to a configured Account inbox.
    """
    if (
        "inbox_type" in raw_payload
        and "account_id" in raw_payload
        and "external_thread_id" in raw_payload
    ):
        return "ALREADY_CANONICAL", raw_payload

    event_name = str(raw_payload.get("event") or "").strip().lower()
    if event_name != "message_created":
        return f"IGNORED_EVENT:{event_name or 'unknown'}", None

    inbox_obj = _as_dict(raw_payload.get("inbox"))
    conv_obj = _as_dict(raw_payload.get("conversation"))
    raw_inbox_id = inbox_obj.get("id") or conv_obj.get("inbox_id")
    if raw_inbox_id is None or isinstance(raw_inbox_id, bool):
        return "UNMAPPED_INBOX", None

    try:
        inbox_id = int(raw_inbox_id)
    except (TypeError, ValueError):
        return "UNMAPPED_INBOX", None

    acc = db.query(Account).filter(Account.chatwoot_inbox_id == inbox_id).first()
    if acc is None:
        return "UNMAPPED_INBOX", None

    channel_str = str(inbox_obj.get("channel_type") or "")
    channel_upper = acc.channel_type.upper()
    if channel_upper == ChannelType.FANPAGE.value or "FacebookPage" in channel_str:
        inbox_type = "FANPAGE_NATIVE"
    elif channel_upper == ChannelType.WEBSITE.value or "WebWidget" in channel_str:
        inbox_type = "WEBSITE_WIDGET"
    elif channel_upper == ChannelType.ZALO.value:
        inbox_type = "ZALO_API_CHANNEL"
    elif channel_upper == ChannelType.TIKTOK.value:
        inbox_type = "TIKTOK_API_CHANNEL"
    else:
        inbox_type = "PERSONAL_API_CHANNEL"

    # Chatwoot message_type can be string ("incoming"/"outgoing") or int (0=incoming, 1=outgoing, 2=activity)
    raw_mtype = raw_payload.get("message_type")
    if isinstance(raw_mtype, int) and not isinstance(raw_mtype, bool):
        if raw_mtype == 0:
            msg_type = "incoming"
        elif raw_mtype == 1:
            msg_type = "outgoing"
        else:
            return "IGNORED_EVENT:activity_message", None
    else:
        msg_type = str(raw_mtype or "").strip().lower()
        if msg_type not in ("incoming", "outgoing"):
            return f"IGNORED_EVENT:message_type_{msg_type or 'unknown'}", None

    conv_id = conv_obj.get("id")
    meta_obj = _as_dict(conv_obj.get("meta"))
    meta_sender = _as_dict(meta_obj.get("sender"))
    contact_inbox = _as_dict(conv_obj.get("contact_inbox"))
    msg_sender = _as_dict(raw_payload.get("sender"))

    external_thread_id = (
        str(contact_inbox.get("source_id") or "").strip()
        or str(meta_sender.get("identifier") or "").strip()
        or (f"cw_conv_{conv_id}" if conv_id is not None else "")
    )
    if not external_thread_id:
        return "IGNORED_EVENT:missing_thread_id", None

    cw_msg_id = raw_payload.get("id")
    external_msg_id = str(
        raw_payload.get("source_id")
        or (f"cw_msg_{cw_msg_id}" if cw_msg_id is not None else f"cw_msg_{int(time.time() * 1000)}")
    )

    content_attrs = _as_dict(raw_payload.get("content_attributes"))
    source_id = (
        str(raw_payload.get("source_id") or "").strip()
        or str(raw_payload.get("echo_id") or "").strip()
        or str(content_attrs.get("external_echo_id") or "").strip()
        or None
    )

    customer_name = (
        str(meta_sender.get("name") or "").strip()
        or (str(msg_sender.get("name") or "").strip() if msg_type == "incoming" else "")
        or None
    )

    normalized: dict[str, Any] = {
        "inbox_type": inbox_type,
        "account_id": acc.id,
        "external_thread_id": external_thread_id,
        "external_msg_id": external_msg_id,
        "message_type": msg_type,
        "private": bool(raw_payload.get("private", False)),
        "source_id": source_id,
        "content_text": str(raw_payload.get("content") or ""),
        "chatwoot_conversation_id": int(conv_id) if isinstance(conv_id, int) and not isinstance(conv_id, bool) else None,
        "chatwoot_message_id": int(cw_msg_id) if isinstance(cw_msg_id, int) and not isinstance(cw_msg_id, bool) else None,
        "customer_name": customer_name,
    }
    return "NORMALIZED", normalized


@dataclass
class ChatwootDeliveryRecord:
    endpoint: str
    payload: dict[str, Any]
    source_id: str | None = None
    private: bool = False


class ChatwootClient:
    """
    Adapter for Chatwoot Server API (Omnichannel Hub for Facebook 5 Sales, Fanpage, Zalo, TikTok, Website):
    - Auto-provisions Contacts & Conversations in the right Sale's API Channel Inbox.
    - Pushes inbound/outbound Personal Messenger messages with `source_id=br:{dispatch_id}` to prevent echo loops.
    - Posts Private Notes (`private=True`) for `AI_DRAFT` suggestions or delivery status updates.
    - Attaches source attribution labels (`src:group:<group_id>`) and outcome labels (`WON`/`LOST`).
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_token: str | None = None,
        chatwoot_account_id: int | None = None,
        dry_run: bool = True,
        http_client: Any | None = None,
    ):
        self.base_url = (base_url or settings.chatwoot_base_url).rstrip("/")
        self.api_token = api_token if api_token is not None else settings.chatwoot_api_access_token
        self.chatwoot_account_id = (
            chatwoot_account_id if chatwoot_account_id is not None else settings.chatwoot_account_id
        )
        self.dry_run = dry_run or not bool(self.api_token)
        self._http_client = http_client
        self.history: list[ChatwootDeliveryRecord] = []

    def _headers(self) -> dict[str, str]:
        return {"api_access_token": self.api_token}

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.request(method, url, headers=self._headers(), **kwargs)
        with httpx.Client(timeout=8.0) as client:
            return client.request(method, url, headers=self._headers(), **kwargs)

    def _fetch_inboxes_for_account(self, account_id: int) -> tuple[httpx.Response, list[dict[str, Any]]]:
        endpoint = f"{self.base_url}/api/v1/accounts/{account_id}/inboxes"
        resp = self._request("GET", endpoint)
        if resp.status_code != 200:
            return resp, []
        data = resp.json()
        raw_inboxes = data.get("payload", data) if isinstance(data, dict) else data
        inboxes = [
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "channel_type": item.get("channel_type"),
            }
            for item in (raw_inboxes if isinstance(raw_inboxes, list) else [])
            if isinstance(item, dict)
        ]
        return resp, inboxes

    def _detect_profile_account_id(self) -> tuple[int | None, dict[str, Any]]:
        """Query Chatwoot `/api/v1/profile` to detect the token owner's real account_id."""
        try:
            prof_resp = self._request("GET", f"{self.base_url}/api/v1/profile")
            if prof_resp.status_code != 200:
                return None, {}
            prof = prof_resp.json()
            if not isinstance(prof, dict):
                return None, {}
            raw_aid = prof.get("account_id")
            if isinstance(raw_aid, int) and not isinstance(raw_aid, bool) and raw_aid > 0:
                return raw_aid, prof
            accts = prof.get("accounts")
            if isinstance(accts, list):
                for a in accts:
                    if isinstance(a, dict):
                        aid = a.get("id")
                        if isinstance(aid, int) and not isinstance(aid, bool) and aid > 0:
                            return aid, prof
            return None, prof
        except Exception:
            return None, {}

    def check_connection(self) -> dict[str, Any]:
        """Verify Chatwoot API reachability, auto-detect mismatched account_id via /profile, and list Inboxes."""
        if not self.api_token or not self.api_token.strip():
            return {
                "ok": False,
                "reachable": False,
                "inboxes": [],
                "account_id": self.chatwoot_account_id,
                "error": "Chưa cấu hình CHATWOOT_API_ACCESS_TOKEN trong Cài đặt (Settings) hoặc file .env.",
            }
        try:
            resp, inboxes = self._fetch_inboxes_for_account(self.chatwoot_account_id)
            if resp.status_code == 200:
                return {
                    "ok": True,
                    "reachable": True,
                    "inboxes": inboxes,
                    "account_id": self.chatwoot_account_id,
                    "detected_account_id": self.chatwoot_account_id,
                    "account_id_auto_corrected": False,
                    "error": None,
                }
            if resp.status_code == 401:
                return {
                    "ok": False,
                    "reachable": True,
                    "inboxes": [],
                    "account_id": self.chatwoot_account_id,
                    "error": "Chatwoot từ chối xác thực (HTTP 401) — API Access Token chưa đúng hoặc đã hết hạn.",
                }
            if resp.status_code in (403, 404):
                detected_aid, prof = self._detect_profile_account_id()
                if detected_aid is not None and detected_aid != self.chatwoot_account_id:
                    retry_resp, retry_inboxes = self._fetch_inboxes_for_account(detected_aid)
                    if retry_resp.status_code == 200:
                        self.chatwoot_account_id = detected_aid
                        return {
                            "ok": True,
                            "reachable": True,
                            "inboxes": retry_inboxes,
                            "account_id": detected_aid,
                            "detected_account_id": detected_aid,
                            "account_id_auto_corrected": True,
                            "profile_name": prof.get("name") or prof.get("available_name"),
                            "error": None,
                        }
                return {
                    "ok": False,
                    "reachable": True,
                    "inboxes": [],
                    "account_id": self.chatwoot_account_id,
                    "detected_account_id": detected_aid,
                    "error": (
                        f"Chatwoot đang chạy nhưng không tìm thấy Account ID #{self.chatwoot_account_id} (HTTP {resp.status_code}). "
                        + (
                            f"Tài khoản thật trên Chatwoot là Account ID #{detected_aid} — hãy đổi CHATWOOT_ACCOUNT_ID={detected_aid}."
                            if detected_aid
                            else "Hãy kiểm tra lại CHATWOOT_ACCOUNT_ID trong Cài đặt."
                        )
                    ),
                }
            resp.raise_for_status()
            return {
                "ok": False,
                "reachable": True,
                "inboxes": [],
                "account_id": self.chatwoot_account_id,
                "error": f"Chatwoot trả về HTTP {resp.status_code}.",
            }
        except httpx.ConnectError:
            return {
                "ok": False,
                "reachable": False,
                "inboxes": [],
                "account_id": self.chatwoot_account_id,
                "error": f"Không thể kết nối tới Chatwoot tại {self.base_url} (dịch vụ chưa chạy hoặc sai địa chỉ/cổng).",
            }
        except httpx.TimeoutException:
            return {
                "ok": False,
                "reachable": False,
                "inboxes": [],
                "account_id": self.chatwoot_account_id,
                "error": f"Kết nối tới Chatwoot tại {self.base_url} bị quá thời gian chờ (timeout).",
            }
        except Exception as exc:
            return {
                "ok": False,
                "reachable": False,
                "inboxes": [],
                "account_id": self.chatwoot_account_id,
                "error": f"Không kết nối được Chatwoot tại {self.base_url}: {type(exc).__name__}",
            }

    def ensure_contact_and_conversation(
        self,
        *,
        inbox_id: int,
        external_thread_id: str,
        customer_name: str | None = None,
        source_tag: str | None = None,
    ) -> int | None:
        """
        Ensure a Contact + Conversation exist in Chatwoot for `(inbox_id, external_thread_id)`.
        Returns the integer `chatwoot_conversation_id`, or `None` in dry-run / on failure (never guesses `1001`).
        """
        if self.dry_run or inbox_id <= 0 or not external_thread_id.strip():
            return None

        acct_base = f"{self.base_url}/api/v1/accounts/{self.chatwoot_account_id}"
        try:
            search_resp = self._request(
                "GET",
                f"{acct_base}/contacts/search",
                params={"q": external_thread_id},
            )
            contact_id: int | None = None
            if search_resp.status_code == 200:
                s_data = search_resp.json()
                payload_list = s_data.get("payload", []) if isinstance(s_data, dict) else []
                for c in payload_list:
                    if isinstance(c, dict) and str(c.get("identifier") or "") == external_thread_id:
                        cid = c.get("id")
                        if isinstance(cid, int) and not isinstance(cid, bool):
                            contact_id = cid
                            break

            if contact_id is None:
                create_c_resp = self._request(
                    "POST",
                    f"{acct_base}/contacts",
                    json={
                        "inbox_id": inbox_id,
                        "name": customer_name or f"Khách FB {external_thread_id[:16]}",
                        "identifier": external_thread_id,
                    },
                )
                create_c_resp.raise_for_status()
                c_json = create_c_resp.json()
                c_payload = c_json.get("payload", c_json) if isinstance(c_json, dict) else {}
                c_obj = c_payload.get("contact", c_payload) if isinstance(c_payload, dict) else {}
                cid_val = c_obj.get("id")
                if isinstance(cid_val, int) and not isinstance(cid_val, bool):
                    contact_id = cid_val

            if contact_id is None:
                return None

            conv_resp = self._request(
                "POST",
                f"{acct_base}/conversations",
                json={
                    "source_id": external_thread_id,
                    "inbox_id": inbox_id,
                    "contact_id": contact_id,
                },
            )
            conv_resp.raise_for_status()
            conv_json = conv_resp.json()
            cw_conv_id = conv_json.get("id") if isinstance(conv_json, dict) else None
            if not isinstance(cw_conv_id, int) or isinstance(cw_conv_id, bool) or cw_conv_id <= 0:
                return None

            if source_tag:
                try:
                    self.add_conversation_labels(
                        chatwoot_conversation_id=cw_conv_id,
                        labels=[source_tag],
                    )
                except Exception:
                    pass
            return cw_conv_id
        except Exception:
            return None

    def create_message(
        self,
        *,
        chatwoot_conversation_id: int,
        content: str,
        message_type: str = "outgoing",  # incoming | outgoing
        private: bool = False,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Call `POST /api/v1/accounts/{account_id}/conversations/{conversation_id}/messages`.
        When AI or Bridge sends an outbound message, `source_id` MUST start with `br:` so the
        Chatwoot webhook router recognizes and drops the echo.
        """
        endpoint = (
            f"{self.base_url}/api/v1/accounts/{self.chatwoot_account_id}"
            f"/conversations/{chatwoot_conversation_id}/messages"
        )
        payload: dict[str, Any] = {
            "content": content,
            "message_type": message_type,
            "private": private,
        }
        if source_id:
            payload["source_id"] = source_id
            payload["echo_id"] = source_id

        self.history.append(
            ChatwootDeliveryRecord(
                endpoint=endpoint,
                payload=payload,
                source_id=source_id,
                private=private,
            )
        )

        if self.dry_run:
            return {"id": len(self.history) + 5000, **payload}

        resp = self._request("POST", endpoint, json=payload)
        resp.raise_for_status()
        return resp.json()

    def create_ai_draft_private_note(
        self,
        *,
        chatwoot_conversation_id: int,
        draft_text: str,
        referenced_skus: list[str],
    ) -> dict[str, Any]:
        """02-workflows.md §2: In AI_DRAFT mode, write a Private Note (`private=True`) into Chatwoot and NEVER send to Facebook."""
        sku_tag = ", ".join(referenced_skus) if referenced_skus else "N/A"
        note_content = f"🤖 **[AI Nháp Gợi Ý — SKU: {sku_tag}]**\n\n{draft_text}"
        return self.create_message(
            chatwoot_conversation_id=chatwoot_conversation_id,
            content=note_content,
            message_type="outgoing",
            private=True,
        )

    def add_conversation_labels(
        self,
        *,
        chatwoot_conversation_id: int,
        labels: list[str],
    ) -> dict[str, Any]:
        """15-assessment §3.3 & 08-validation §2: Attach labels like `src:group:grp_sv`, `QUALIFIED_LEAD`, `WON`, `LOST`."""
        endpoint = (
            f"{self.base_url}/api/v1/accounts/{self.chatwoot_account_id}"
            f"/conversations/{chatwoot_conversation_id}/labels"
        )
        payload = {"labels": labels}
        self.history.append(ChatwootDeliveryRecord(endpoint=endpoint, payload=payload))

        if self.dry_run:
            return payload

        resp = self._request("POST", endpoint, json=payload)
        resp.raise_for_status()
        return resp.json()
