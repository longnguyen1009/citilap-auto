"""Offline receipt validation and single-attempt tests for Meta Messenger text/image sends."""
from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from app.connectors import meta_graph
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    ExternalConnection,
    MessengerMode,
)

PAGE_ID = "90011223344"
RECIPIENT_PSID = "887766554433"
TEST_TOKEN = "EAAB_TEST_SECRET_TOKEN_999"
VALID_IMAGE_URL = "https://media.citilap.test/api/media/files/laptop_01.png"


def _seed_meta_page(db: Session) -> tuple[Account, ExternalConnection]:
    acc = Account(
        id="acc_meta_receipt_test",
        name="Meta Receipt Page",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        stop_flag=False,
    )
    db.add(acc)
    db.flush()
    conn = ExternalConnection(
        id="conn_meta_receipt_test",
        connector_type="meta_page",
        label="Meta Receipt Page",
        external_id=PAGE_ID,
        account_id=acc.id,
        perm_level="safe",
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict(
            {"page_id": PAGE_ID, "page_token": TEST_TOKEN}
        ),
    )
    db.add(conn)
    db.commit()
    return acc, conn


def _call_sender(
    kind: str,
    db: Session,
    *,
    account_id: str,
    recipient_psid: str = RECIPIENT_PSID,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    if kind == "text":
        return meta_graph.fb_page_send_messenger_reply(
            db,
            recipient_psid=recipient_psid,
            message="Dạ máy còn sẵn kho ạ",
            page_ref=PAGE_ID,
            account_id=account_id,
            client=client,
        )
    return meta_graph.fb_page_send_messenger_image(
        db,
        recipient_psid=recipient_psid,
        image_url=VALID_IMAGE_URL,
        page_ref=PAGE_ID,
        account_id=account_id,
        client=client,
    )


@pytest.mark.parametrize("kind", ["text", "image"])
@pytest.mark.parametrize(
    ("payload", "expected_mid", "expected_recipient"),
    [
        (
            {"message_id": "m_valid_receipt_001", "recipient_id": RECIPIENT_PSID},
            "m_valid_receipt_001",
            RECIPIENT_PSID,
        ),
        (
            {"message_id": "m_" + "x" * 117, "recipient_id": RECIPIENT_PSID},
            "m_" + "x" * 117,
            RECIPIENT_PSID,
        ),
        ({"message_id": "mid.$cAA1234567890_ok"}, "mid.$cAA1234567890_ok", None),
        (
            {"message_id": "m_valid_null_recipient", "recipient_id": None},
            "m_valid_null_recipient",
            None,
        ),
    ],
)
def test_meta_messenger_valid_receipts_succeed_once(
    db_session: Session,
    kind: str,
    payload: dict[str, Any],
    expected_mid: str,
    expected_recipient: str | None,
) -> None:
    acc, _conn = _seed_meta_page(db_session)
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        res = _call_sender(kind, db_session, account_id=acc.id, client=cli)

    assert calls == ["POST"]
    assert res == {
        "ok": True,
        "message_id": expected_mid,
        "recipient_id": expected_recipient,
    }
    assert len(f"meta_out_{res['message_id']}") <= 128


@pytest.mark.parametrize("kind", ["text", "image"])
@pytest.mark.parametrize(
    "bad_body",
    [
        {},
        {"message_id": None, "recipient_id": RECIPIENT_PSID},
        {"message_id": True, "recipient_id": RECIPIENT_PSID},
        {"message_id": False, "recipient_id": RECIPIENT_PSID},
        {"message_id": 123456, "recipient_id": RECIPIENT_PSID},
        {"message_id": ["m_1"], "recipient_id": RECIPIENT_PSID},
        {"message_id": {"id": "m_1"}, "recipient_id": RECIPIENT_PSID},
        {"message_id": "", "recipient_id": RECIPIENT_PSID},
        {"message_id": "   ", "recipient_id": RECIPIENT_PSID},
        {"message_id": " m_leading", "recipient_id": RECIPIENT_PSID},
        {"message_id": "m_trailing ", "recipient_id": RECIPIENT_PSID},
        {"message_id": "m_with space", "recipient_id": RECIPIENT_PSID},
        {"message_id": "m_newline\n", "recipient_id": RECIPIENT_PSID},
        {"message_id": "m_nul\x00id", "recipient_id": RECIPIENT_PSID},
        {"message_id": "0", "recipient_id": RECIPIENT_PSID},
        {"message_id": "null", "recipient_id": RECIPIENT_PSID},
        {"message_id": "NULL", "recipient_id": RECIPIENT_PSID},
        {"message_id": "None", "recipient_id": RECIPIENT_PSID},
        {"message_id": "undefined", "recipient_id": RECIPIENT_PSID},
        {"message_id": "true", "recipient_id": RECIPIENT_PSID},
        {"message_id": "false", "recipient_id": RECIPIENT_PSID},
        {"message_id": "NaN", "recipient_id": RECIPIENT_PSID},
        {"message_id": "unknown", "recipient_id": RECIPIENT_PSID},
        # 120 chars -> "meta_out_" + mid is 129 chars (> OutboundDispatch.external_msg_id String(128))
        {"message_id": "m_" + "a" * 118, "recipient_id": RECIPIENT_PSID},
        # Mismatched / malformed recipient_id when returned
        {"message_id": "m_ok_1", "recipient_id": "999999999999"},
        {"message_id": "m_ok_1", "recipient_id": ""},
        {"message_id": "m_ok_1", "recipient_id": f" {RECIPIENT_PSID} "},
        {"message_id": "m_ok_1", "recipient_id": True},
        {"message_id": "m_ok_1", "recipient_id": int(RECIPIENT_PSID)},
        {"message_id": "m_ok_1", "recipient_id": [RECIPIENT_PSID]},
        # Contradictory error + message_id
        {"message_id": "m_maybe_sent", "error": {"code": 100, "message": "ambiguous"}},
        # Non-dict JSON payloads
        ["m_ok_1"],
        "ok",
    ],
)
def test_meta_messenger_invalid_or_mismatched_receipt_is_uncertain(
    db_session: Session,
    kind: str,
    bad_body: Any,
) -> None:
    acc, _conn = _seed_meta_page(db_session)
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(200, json=bad_body)

    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        res = _call_sender(kind, db_session, account_id=acc.id, client=cli)

    assert calls == ["POST"]
    assert res["ok"] is False
    assert res["uncertain"] is True
    assert "message_id" not in res
    assert TEST_TOKEN not in str(res.get("error") or "")


@pytest.mark.parametrize("kind", ["text", "image"])
@pytest.mark.parametrize(
    "failure_mode",
    ["read_timeout", "connect_timeout", "remote_protocol", "http_408", "http_500", "http_502_html", "http_200_html"],
)
def test_meta_messenger_transport_5xx_and_malformed_html_are_uncertain_without_leak(
    db_session: Session,
    kind: str,
    failure_mode: str,
) -> None:
    acc, _conn = _seed_meta_page(db_session)
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        if failure_mode == "read_timeout":
            raise httpx.ReadTimeout(f"timeout on {req.url}", request=req)
        if failure_mode == "connect_timeout":
            raise httpx.ConnectTimeout(f"connect timeout {req.url}", request=req)
        if failure_mode == "remote_protocol":
            raise httpx.RemoteProtocolError("server disconnected after send", request=req)
        if failure_mode == "http_408":
            return httpx.Response(408, json={"error": {"message": "Request Timeout"}})
        if failure_mode == "http_500":
            return httpx.Response(500, json={"error": {"message": "Internal error"}})
        if failure_mode == "http_502_html":
            return httpx.Response(502, text="<html>502 Bad Gateway</html>")
        return httpx.Response(200, text="<html>unexpected proxy body</html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        res = _call_sender(kind, db_session, account_id=acc.id, client=cli)

    assert calls == ["POST"]
    assert res["ok"] is False
    assert res["uncertain"] is True
    assert TEST_TOKEN not in str(res.get("error") or "")


@pytest.mark.parametrize("kind", ["text", "image"])
@pytest.mark.parametrize(
    ("error_payload", "expected_hint"),
    [
        (
            {
                "error": {
                    "code": 10,
                    "error_subcode": 2018278,
                    "message": "This message is sent outside of allowed window.",
                }
            },
            "24 giờ",
        ),
        (
            {
                "error": {
                    "code": 1545041,
                    "message": "Outside 24h window",
                }
            },
            "24 giờ",
        ),
        (
            {
                "error": {
                    "code": 551,
                    "message": "This person isn't available right now.",
                }
            },
            "không nhận được tin nhắn",
        ),
        (
            {
                "error": {
                    "code": 190,
                    "message": "Error validating access token",
                }
            },
            "Token đã hết hạn",
        ),
    ],
)
def test_meta_messenger_clean_refusal_is_failed_with_friendly_error_not_uncertain(
    db_session: Session,
    kind: str,
    error_payload: dict[str, Any],
    expected_hint: str,
) -> None:
    acc, _conn = _seed_meta_page(db_session)
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(400, json=error_payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        res = _call_sender(kind, db_session, account_id=acc.id, client=cli)

    assert calls == ["POST"]
    assert res["ok"] is False
    assert res["uncertain"] is False
    assert expected_hint in str(res.get("error") or "")
    assert TEST_TOKEN not in str(res.get("error") or "")


@pytest.mark.parametrize("kind", ["text", "image"])
@pytest.mark.parametrize(
    ("status_code", "error_payload", "expected_hint"),
    [
        (429, {"error": {"code": 613, "message": "Calls to this api have exceeded the rate limit."}}, "Rate Limit"),
        (400, {"error": {"code": 613, "message": "Rate limit exceeded"}}, "Rate Limit"),
        (400, {"error": {"code": 1200, "message": "Temporary send message failure."}}, "tạm thời chưa gửi được"),
    ],
)
def test_meta_messenger_disables_automatic_rate_limit_retry_even_with_default_client(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    status_code: int,
    error_payload: dict[str, Any],
    expected_hint: str,
) -> None:
    acc, _conn = _seed_meta_page(db_session)
    calls: list[str] = []
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(status_code, json=error_payload)

    real_client = httpx.Client

    def mock_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(meta_graph.httpx, "Client", mock_client_factory)
    monkeypatch.setattr(meta_graph.time, "sleep", lambda s: sleeps.append(float(s)))

    res = _call_sender(kind, db_session, account_id=acc.id, client=None)

    assert calls == ["POST"], "Messenger text/image sends must never auto-retry on 429/613/1200"
    assert sleeps == []
    assert res["ok"] is False
    assert res["uncertain"] is False
    assert expected_hint in str(res.get("error") or "")


def test_other_meta_graph_post_callers_preserve_default_retry_rate_limit(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acc, _conn = _seed_meta_page(db_session)
    calls: list[str] = []
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"code": 613, "message": "Rate limit"}})
        return httpx.Response(200, json={"id": "reply_cmt_1"})

    real_client = httpx.Client

    def mock_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(meta_graph.httpx, "Client", mock_client_factory)
    monkeypatch.setattr(meta_graph.time, "sleep", lambda s: sleeps.append(float(s)))

    res = meta_graph.fb_page_reply_comment(
        db_session,
        comment_id="cmt_123",
        message="Shop đã inbox anh ạ",
        page_ref=PAGE_ID,
        account_id=acc.id,
        client=None,
    )
    assert res == {"ok": True, "reply_id": "reply_cmt_1", "comment_id": "cmt_123"}
    assert calls == ["POST", "POST"]
    assert len(sleeps) == 1
