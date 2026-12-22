"""Chatwoot REST API Client, Native Webhook Normalizer & HMAC Signature Verifier."""
from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    SenderOrigin,
    SyncState,
    utcnow,
)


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
    if acc.id.startswith("acc_pancake_") and "FacebookPage" not in channel_str:
        inbox_type = "PANCAKE_API_CHANNEL"
    elif channel_upper == ChannelType.FANPAGE.value or "FacebookPage" in channel_str:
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

    def ensure_api_inbox(self, *, name: str, webhook_url: str = "") -> int | None:
        """Ensure an API Channel Inbox exists in Chatwoot by name (or return existing ID)."""
        if self.dry_run or not name.strip():
            return None
        clean_name = name.strip()[:100]
        try:
            resp, inboxes = self._fetch_inboxes_for_account(self.chatwoot_account_id)
            if resp.status_code in (403, 404):
                chk = self.check_connection()
                if not chk.get("ok"):
                    return None
                inboxes = chk.get("inboxes") or []
            for ib in inboxes:
                if str(ib.get("name") or "").strip().lower() == clean_name.lower():
                    ib_id = ib.get("id")
                    if isinstance(ib_id, int) and not isinstance(ib_id, bool) and ib_id > 0:
                        return ib_id
            create_resp = self._request(
                "POST",
                f"{self.base_url}/api/v1/accounts/{self.chatwoot_account_id}/inboxes",
                json={
                    "name": clean_name,
                    "channel": {
                        "type": "api",
                        "webhook_url": webhook_url,
                    },
                },
            )
            if create_resp.status_code not in (200, 201):
                return None
            c_json = create_resp.json()
            new_id = c_json.get("id") if isinstance(c_json, dict) else None
            return new_id if isinstance(new_id, int) and not isinstance(new_id, bool) and new_id > 0 else None
        except Exception:
            return None

    def ensure_account_webhook(
        self,
        *,
        webhook_url: str,
        subscriptions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Ensure Chatwoot Account Webhook points to Bridge `/api/webhooks/chatwoot`."""
        if self.dry_run or not webhook_url.strip():
            return {"ok": False, "reason": "dry_run_or_empty_url"}
        subs = subscriptions or ["message_created", "conversation_status_changed"]
        acct_wh_url = f"{self.base_url}/api/v1/accounts/{self.chatwoot_account_id}/webhooks"
        try:
            list_resp = self._request("GET", acct_wh_url)
            if list_resp.status_code == 200:
                data = list_resp.json()
                wh_list = (
                    (data.get("payload") or {}).get("webhooks")
                    if isinstance(data, dict) and isinstance(data.get("payload"), dict)
                    else (data.get("payload") if isinstance(data, dict) else data)
                )
                if isinstance(wh_list, list):
                    for w in wh_list:
                        if isinstance(w, dict) and str(w.get("url") or "").strip() == webhook_url.strip():
                            return {"ok": True, "already_exists": True, "id": w.get("id")}
            create_resp = self._request(
                "POST",
                acct_wh_url,
                json={"webhook": {"url": webhook_url.strip(), "subscriptions": subs}},
            )
            if create_resp.status_code in (200, 201):
                return {"ok": True, "created": True}
            return {"ok": False, "status_code": create_resp.status_code}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def build_default_chatwoot_bridge_webhook_url(base_override: str | None = None) -> str:
    """
    Build the Bridge webhook URL that Chatwoot should call:
    - When Chatwoot runs in local Docker (`127.0.0.1:3000` / `localhost:3000`), uses `http://host.docker.internal:8080`
      unless `base_override` is explicitly supplied.
    - Appends `?webhook_token=<secret>` when `chatwoot_webhook_auth_mode == 'v3_14_shared_token'`.
    """
    base = (base_override or "").strip().rstrip("/")
    if not base:
        cw_low = (settings.chatwoot_base_url or "").lower()
        if "127.0.0.1" in cw_low or "localhost" in cw_low:
            base = "http://host.docker.internal:8080"
        else:
            base = (settings.meta_oauth_public_base_url or "http://127.0.0.1:8080").strip().rstrip("/")
    url = f"{base}/api/webhooks/chatwoot"
    if (
        settings.chatwoot_webhook_auth_mode.strip().lower() == "v3_14_shared_token"
        and settings.chatwoot_webhook_secret.strip()
    ):
        url = f"{url}?webhook_token={settings.chatwoot_webhook_secret.strip()}"
    return url


def sync_single_conversation_to_chatwoot(
    db: Session,
    conv: Conversation,
    *,
    chatwoot_client: ChatwootClient | None = None,
) -> dict[str, Any]:
    """
    Best-effort idempotent sync of one Bridge `Conversation` and any unsynced `Message` rows
    into Chatwoot (`chatwoot_conversation_id` + `chatwoot_message_id`).
    No-ops cleanly in offline/test mode when `CHATWOOT_API_ACCESS_TOKEN` is empty.
    """
    cw = chatwoot_client or ChatwootClient(dry_run=not bool(settings.chatwoot_api_access_token.strip()))
    if cw.dry_run:
        return {"ok": False, "skipped": "dry_run"}

    acc = db.get(Account, conv.account_id)
    if acc is None:
        return {"ok": False, "skipped": "missing_account"}

    # Verify or auto-provision the Account's API Inbox on Chatwoot
    resp_ib, live_inboxes = cw._fetch_inboxes_for_account(cw.chatwoot_account_id)
    if resp_ib.status_code != 200:
        chk = cw.check_connection()
        if not chk.get("ok"):
            return {"ok": False, "error": chk.get("error")}
        live_inboxes = chk.get("inboxes") or []

    live_ids = {int(i["id"]) for i in live_inboxes if isinstance(i.get("id"), int)}
    inbox_id = acc.chatwoot_inbox_id if (acc.chatwoot_inbox_id and acc.chatwoot_inbox_id in live_ids) else None
    if inbox_id is None:
        inbox_label = acc.name or acc.id
        created_ib = cw.ensure_api_inbox(name=inbox_label)
        if created_ib is not None:
            acc.chatwoot_inbox_id = created_ib
            inbox_id = created_ib
            db.commit()

    if inbox_id is None:
        return {"ok": False, "error": "could_not_provision_inbox"}

    cw_conv_id = conv.chatwoot_conversation_id
    if cw_conv_id is None or cw_conv_id <= 0:
        cw_conv_id = cw.ensure_contact_and_conversation(
            inbox_id=inbox_id,
            external_thread_id=conv.external_thread_id,
            customer_name=conv.customer_name,
            source_tag=conv.source_tag,
        )
        if cw_conv_id is not None and cw_conv_id > 0:
            conv.chatwoot_conversation_id = cw_conv_id
            db.commit()

    if cw_conv_id is None or cw_conv_id <= 0:
        return {"ok": False, "error": "could_not_provision_conversation"}

    unsynced_msgs = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.chatwoot_message_id.is_(None),
        )
        .order_by(Message.created_at.asc(), Message.id.asc())
        .limit(80)
        .all()
    )
    pushed = 0
    for m in unsynced_msgs:
        txt = (m.content_text or "").strip()
        if not txt:
            continue
        is_private_draft = txt.startswith("[AI NHÁP") or txt.startswith("🤖 **[AI Nháp")
        m_type = "incoming" if m.sender_origin == SenderOrigin.CUSTOMER.value else "outgoing"
        src_id = f"br:sync:{m.id}"
        try:
            res_msg = cw.create_message(
                chatwoot_conversation_id=cw_conv_id,
                content=txt,
                message_type=m_type,
                private=is_private_draft,
                source_id=src_id,
            )
            cw_mid = res_msg.get("id") if isinstance(res_msg, dict) else None
            if isinstance(cw_mid, int) and not isinstance(cw_mid, bool) and cw_mid > 0:
                m.chatwoot_message_id = cw_mid
            else:
                m.chatwoot_message_id = -1
            pushed += 1
        except Exception:
            break
    if pushed > 0:
        db.commit()

    return {
        "ok": True,
        "inbox_id": inbox_id,
        "chatwoot_conversation_id": cw_conv_id,
        "messages_pushed": pushed,
    }


def provision_and_sync_all_to_chatwoot(
    db: Session,
    *,
    bridge_webhook_url: str | None = None,
    chatwoot_client: ChatwootClient | None = None,
) -> dict[str, Any]:
    """
    One-touch Omnichannel Provisioning & Backfill:
    1. Verifies Chatwoot connectivity (auto-correcting `chatwoot_account_id` if needed).
    2. Provisions real Chatwoot API Inboxes for active Sale, Pancake, Zalo & Fanpage accounts.
    3. Registers Bridge's `/api/webhooks/chatwoot` webhook in Chatwoot.
    4. Backfills all unsynced `Conversation` + `Message` rows into Chatwoot so Sales see full history immediately.
    """
    cw = chatwoot_client or ChatwootClient(dry_run=not bool(settings.chatwoot_api_access_token.strip()))
    if cw.dry_run:
        return {"ok": False, "error": "Chưa cấu hình CHATWOOT_API_ACCESS_TOKEN."}

    chk = cw.check_connection()
    if not chk.get("ok"):
        return {"ok": False, "error": chk.get("error") or "Không thể kết nối Chatwoot."}

    live_inboxes = chk.get("inboxes") or []
    live_ids = {int(i["id"]) for i in live_inboxes if isinstance(i.get("id"), int)}
    wh_url = build_default_chatwoot_bridge_webhook_url(bridge_webhook_url)
    wh_res = cw.ensure_account_webhook(webhook_url=wh_url)

    # Provision API inboxes for accounts that either have conversations or are active primary channels
    conv_acc_ids = {row[0] for row in db.query(Conversation.account_id).distinct().all() if row[0]}
    inboxes_ready = 0
    for acc in db.query(Account).order_by(Account.id).all():
        should_provision = (
            acc.id in conv_acc_ids
            or acc.id == "acc_sale_1"
            or acc.id.startswith("acc_pancake_")
            or acc.id.startswith("acc_zalo_")
        )
        if not should_provision:
            continue
        if acc.chatwoot_inbox_id and acc.chatwoot_inbox_id in live_ids:
            inboxes_ready += 1
            continue
        new_ib = cw.ensure_api_inbox(name=acc.name or acc.id)
        if new_ib is not None:
            acc.chatwoot_inbox_id = new_ib
            live_ids.add(new_ib)
            inboxes_ready += 1
    db.commit()

    convs_synced = 0
    msgs_pushed = 0
    for conv in db.query(Conversation).order_by(Conversation.created_at.asc()).limit(200).all():
        res_c = sync_single_conversation_to_chatwoot(db, conv, chatwoot_client=cw)
        if res_c.get("ok"):
            convs_synced += 1
            msgs_pushed += int(res_c.get("messages_pushed") or 0)

    return {
        "ok": True,
        "account_id": cw.chatwoot_account_id,
        "account_id_auto_corrected": bool(chk.get("account_id_auto_corrected")),
        "inboxes_ready": inboxes_ready,
        "webhook": wh_res,
        "webhook_url": wh_url,
        "conversations_synced": convs_synced,
        "messages_pushed": msgs_pushed,
    }


def _parse_chatwoot_timestamp(raw_ts: Any, *, fallback: datetime | None = None) -> datetime:
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return datetime.fromtimestamp(float(raw_ts), tz=UTC)
    if isinstance(raw_ts, str) and raw_ts.strip():
        txt = raw_ts.strip()
        if txt.isdigit():
            return datetime.fromtimestamp(float(txt), tz=UTC)
        try:
            dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
    return fallback or utcnow()


def _chatwoot_id(value: Any) -> int | None:
    # Chatwoot keys use SQLAlchemy Integer (signed int4 on PostgreSQL).
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 < value < 2**31 else None


def pull_recent_conversations_from_chatwoot(
    db: Session,
    *,
    lookback_days: int = 7,
    max_pages: int = 5,
    chatwoot_client: ChatwootClient | None = None,
) -> dict[str, Any]:
    """
    Pull recent conversations & messages from Chatwoot (within `lookback_days`, default 7 days)
    into Bridge DB idempotently, skipping private notes and `br:` outbound echoes.
    """
    from datetime import timedelta

    from app.core.message_semantics import classify_message_content, upsert_message_content

    cw = chatwoot_client or ChatwootClient(dry_run=not bool(settings.chatwoot_api_access_token.strip()))
    if cw.dry_run:
        return {"ok": False, "skipped": "dry_run", "conversations_imported": 0, "messages_imported": 0}

    configured_account = cw.chatwoot_account_id
    tenant = _chatwoot_id(configured_account)
    chk = cw.check_connection()
    if not chk.get("ok"):
        return {
            "ok": False,
            "error": chk.get("error") or "Không thể kết nối Chatwoot.",
            "conversations_imported": 0,
            "messages_imported": 0,
        }

    if tenant is None or cw.chatwoot_account_id != tenant or _chatwoot_id(chk.get("account_id", tenant)) != tenant:
        cw.chatwoot_account_id = configured_account
        return {"ok": False, "skipped": "chatwoot_account_mismatch", "conversations_imported": 0, "messages_imported": 0}

    cutoff_dt = utcnow() - timedelta(days=max(1, int(lookback_days)))
    cutoff_epoch = cutoff_dt.timestamp()
    acc_by_inbox_id = {a.chatwoot_inbox_id: a for a in db.query(Account).filter(Account.chatwoot_inbox_id > 0)}
    if not acc_by_inbox_id:
        return {"ok": True, "conversations_imported": 0, "messages_imported": 0}

    convs_imported = 0
    msgs_imported = 0
    seen_cw_conv_ids: set[int] = set()

    for page_num in range(1, max(1, int(max_pages)) + 1):
        try:
            resp = cw._request(
                "GET",
                f"{cw.base_url}/api/v1/accounts/{cw.chatwoot_account_id}/conversations",
                params={"status": "all", "page": page_num},
            )
        except Exception as exc:
            if page_num == 1:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "conversations_imported": 0, "messages_imported": 0}
            break
        if resp.status_code != 200:
            if page_num == 1:
                return {"ok": False, "error": f"HTTP {resp.status_code}", "conversations_imported": 0, "messages_imported": 0}
            break

        raw_data = resp.json() if resp.content else {}
        payload_obj = raw_data.get("data") if isinstance(raw_data, dict) else raw_data
        cw_convs = payload_obj.get("payload") if isinstance(payload_obj, dict) else (payload_obj if isinstance(payload_obj, list) else [])
        if not isinstance(cw_convs, list) or not cw_convs:
            break

        reached_cutoff = False
        for c_item in cw_convs:
            if not isinstance(c_item, dict):
                continue
            cw_cid = _chatwoot_id(c_item.get("id"))
            if cw_cid is None or cw_cid in seen_cw_conv_ids:
                continue

            last_act = c_item.get("last_activity_at") or c_item.get("updated_at") or c_item.get("created_at")
            if last_act is not None:
                last_act_dt = _parse_chatwoot_timestamp(last_act)
                if last_act_dt.timestamp() < cutoff_epoch:
                    reached_cutoff = True
                    continue

            contact = _as_dict(c_item.get("contact_inbox"))
            inbox_id = _chatwoot_id(c_item.get("inbox_id"))
            acc = acc_by_inbox_id.get(inbox_id)
            if (acc is None or inbox_id is None
                    or _chatwoot_id(contact.get("inbox_id", inbox_id)) != inbox_id
                    or _chatwoot_id(_as_dict(c_item.get("inbox")).get("id", inbox_id)) != inbox_id
                    or _chatwoot_id(c_item.get("account_id", tenant)) != tenant):
                continue

            raw_meta = c_item.get("meta")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            raw_sender = meta.get("sender")
            sender_meta = raw_sender if isinstance(raw_sender, dict) else {}
            cust_name = str(sender_meta.get("name") or "").strip() or None
            raw_thread = contact.get("source_id") or sender_meta.get("identifier") or ""
            if not isinstance(raw_thread, (str, int)) or isinstance(raw_thread, bool):
                continue
            thread_ref = str(raw_thread).strip()
            if len(thread_ref) > 128 or "\0" in thread_ref:
                continue
            ext_thread = thread_ref or f"cw_conv_{cw_cid}"

            conv = (
                db.query(Conversation)
                .filter(Conversation.chatwoot_conversation_id == cw_cid)
                .first()
            )
            if conv is not None and (conv.account_id != acc.id or conv.channel_type != acc.channel_type
                                     or (thread_ref and conv.external_thread_id != thread_ref)):
                continue
            if conv is None:
                conv = (
                    db.query(Conversation)
                    .filter(
                        Conversation.channel_type == acc.channel_type,
                        Conversation.account_id == acc.id,
                        Conversation.external_thread_id == ext_thread,
                    )
                    .first()
                )
                if conv is not None and conv.chatwoot_conversation_id not in (None, cw_cid):
                    continue
            seen_cw_conv_ids.add(cw_cid)
            if conv is None:
                conv = Conversation(
                    id=f"conv_cw_{cw_cid}",
                    channel_type=acc.channel_type,
                    account_id=acc.id,
                    external_thread_id=ext_thread,
                    customer_name=cust_name[:256] if cust_name else None,
                    chatwoot_conversation_id=cw_cid,
                    source_tag="src:chatwoot_sync",
                    handoff_state=HandoffState.HUMAN_ACTIVE.value,
                    sync_state=SyncState.READY.value,
                    created_at=_parse_chatwoot_timestamp(c_item.get("created_at")),
                )
                db.add(conv)
                db.flush()
                convs_imported += 1
            else:
                if conv.chatwoot_conversation_id is None:
                    conv.chatwoot_conversation_id = cw_cid
                if cust_name and not conv.customer_name:
                    conv.customer_name = cust_name[:256]

            # Fetch messages for this conversation within 7 days
            try:
                m_resp = cw._request(
                    "GET",
                    f"{cw.base_url}/api/v1/accounts/{cw.chatwoot_account_id}/conversations/{cw_cid}/messages",
                )
            except Exception:
                continue
            if m_resp.status_code != 200:
                continue
            m_data = m_resp.json() if m_resp.content else {}
            m_list = m_data.get("payload") if isinstance(m_data, dict) else (m_data if isinstance(m_data, list) else [])
            if not isinstance(m_list, list):
                continue

            for m_obj in m_list:
                if not isinstance(m_obj, dict) or m_obj.get("private") is True:
                    continue
                cw_mid = _chatwoot_id(m_obj.get("id"))
                if (cw_mid is None or _chatwoot_id(m_obj.get("conversation_id", cw_cid)) != cw_cid
                        or _chatwoot_id(m_obj.get("inbox_id", inbox_id)) != inbox_id
                        or _chatwoot_id(m_obj.get("account_id", tenant)) != tenant):
                    continue
                src_id = str(m_obj.get("source_id") or "").strip() or None
                if src_id and src_id.startswith("br:"):
                    continue
                m_type = m_obj.get("message_type")
                is_incoming = m_type in (0, "incoming")
                is_outgoing = m_type in (1, "outgoing")
                if isinstance(m_type, bool) or not (is_incoming or is_outgoing):
                    continue
                content = str(m_obj.get("content") or "").strip()
                media = m_obj.get("attachments")
                attachments = [
                    {"type": a.get("file_type") or a.get("type"), "url": a.get("data_url") or a.get("url")}
                    for a in media if isinstance(a, dict)
                ] if isinstance(media, list) else []
                if not content and not attachments:
                    continue
                m_ts = _parse_chatwoot_timestamp(m_obj.get("created_at"))
                if m_ts.timestamp() < cutoff_epoch:
                    continue

                ext_mid = f"cw_msg_{cw_mid}"
                exists_msg = db.query(Message).filter_by(chatwoot_message_id=cw_mid).first()
                if exists_msg is None:
                    exists_msg = (
                        db.query(Message)
                        .filter(
                            Message.channel_type == conv.channel_type,
                            Message.account_id == conv.account_id,
                            Message.external_msg_id == ext_mid,
                        )
                        .first()
                    )
                if exists_msg is not None:
                    if exists_msg.chatwoot_message_id is None and exists_msg.conversation_id == conv.id:
                        exists_msg.chatwoot_message_id = cw_mid
                    continue

                stored = Message(
                    id=f"msg_cw_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=conv.channel_type,
                    account_id=conv.account_id,
                    external_msg_id=ext_mid,
                    chatwoot_message_id=cw_mid,
                    sender_origin=SenderOrigin.CUSTOMER.value if is_incoming else SenderOrigin.HUMAN_CHATWOOT.value,
                    source_id=src_id[:128] if src_id else None,
                    content_text=content,
                    created_at=m_ts,
                )
                db.add(stored)
                sender = _as_dict(m_obj.get("sender")) or (sender_meta if is_incoming else {})
                classification = classify_message_content({"attachments": attachments}, content)
                classification.update({
                    "source_provider": "chatwoot", "is_historical": True, "inbox_id": inbox_id,
                    "chatwoot_account_id": tenant, "external_thread_id": conv.external_thread_id,
                    "chatwoot_conversation_id": cw_cid, "remote_message_id": cw_mid,
                    "reply_to_id": _chatwoot_id(_as_dict(m_obj.get("content_attributes")).get("in_reply_to")),
                })
                upsert_message_content(
                    db, message_id=stored.id, classification=classification,
                    sender_id=str(sender.get("id") or m_obj.get("sender_id") or ""),
                    sender_name=str(sender.get("name") or ""),
                )
                conv.context_version = (conv.context_version or 1) + 1
                db.flush()
                msgs_imported += 1

        if reached_cutoff:
            break

    db.commit()
    if msgs_imported > 0:
        from app.core.realtime_bus import publish_inbox_event

        publish_inbox_event(source="chatwoot_backfill", imported=msgs_imported)

    return {
        "ok": True,
        "lookback_days": int(lookback_days),
        "conversations_imported": convs_imported,
        "messages_imported": msgs_imported,
    }
