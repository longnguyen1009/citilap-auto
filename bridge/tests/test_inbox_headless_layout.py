"""Isolated offline headless Chromium layout regression for real Inbox template + CSS."""
from __future__ import annotations

import json
import os
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from sqlalchemy.orm import Session

import app.api as api_mod
from app.config import settings
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
)
from app.db import get_db

STATIC_DIR = Path(__file__).resolve().parents[1] / "app" / "web" / "static"


def _find_cached_chromium() -> str | None:
    local_app = os.environ.get("LOCALAPPDATA") or ""
    roots = [
        Path(local_app) / "ms-playwright" if local_app else None,
        Path.home() / ".cache" / "ms-playwright",
    ]
    for root in roots:
        if not root or not root.exists():
            continue
        for pattern in (
            "chromium-*/chrome-win64/chrome.exe",
            "chromium-*/chrome-linux/chrome",
            "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
        ):
            matches = sorted(root.glob(pattern), reverse=True)
            if matches:
                return str(matches[0])
    return None


@pytest.fixture
def rendered_inbox_html(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[str, str], None, None]:
    monkeypatch.setattr(settings, "admin_api_token", "test_headless_layout_tok")
    acc = Account(
        id="acc_layout_1",
        name="Sale Layout",
        channel_type=ChannelType.ZALO.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conv = Conversation(
        id="conv_layout_1",
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id="zalo:conn_1:peer_1",
        customer_name="Khach Layout",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    msg = Message(
        id="msg_layout_1",
        conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_msg_id="ext_layout_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Em hỏi mẫu ThinkPad T14 còn hàng không ạ?",
    )
    db_session.add_all([acc, conv, msg])
    db_session.commit()

    def _override_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(api_mod.app) as client:
            res = client.get(
                f"/inbox?focus={conv.id}",
                headers={"X-Admin-Token": "test_headless_layout_tok"},
            )
            assert res.status_code == 200
            yield res.text, conv.id
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def test_inbox_headless_layout_composer_accessible_no_clipping(
    rendered_inbox_html: tuple[str, str],
) -> None:
    html_text, conv_id = rendered_inbox_html
    css_bytes = (STATIC_DIR / "app.css").read_bytes()
    js_bytes = (STATIC_DIR / "app.js").read_bytes()

    synthetic_messages = {
        "ok": True,
        "conversation": {
            "id": conv_id,
            "customer_name": "Khach Layout",
            "account_name": "Sale Layout",
            "handoff_state": "HUMAN_ACTIVE",
            "handoff_version": 1,
            "context_version": 1,
            "is_unread": False,
            "peer_kind": "PERSON",
            "source_refs": {"verified": True, "badge_text": "Zalo · Sale Layout"},
            "capabilities": {"send_text": True, "quote": True},
        },
        "messages": [
            {
                "id": "msg_layout_1",
                "sender_origin": "CUSTOMER",
                "sender_name": "Khach Layout",
                "content_text": "Em hỏi mẫu ThinkPad T14 còn hàng không ạ?",
                "created_at": "2026-12-26T02:15:00Z",
            }
        ],
        "has_more": False,
        "next_cursor": None,
    }
    synthetic_live = {
        "ok": True,
        "conversations": [
            {
                "id": conv_id,
                "customer_name": "Khach Layout",
                "channel_short": "Zalo",
                "account_name": "Sale Layout",
                "handoff_state": "HUMAN_ACTIVE",
                "last_message_text": "Em hỏi mẫu ThinkPad T14 còn hàng không ạ?",
                "last_message_at": "09:15 26/12",
                "is_unread": False,
                "unread_count": 0,
            }
        ],
        "has_more": False,
    }

    cached_exe = _find_cached_chromium()
    with sync_playwright() as p:
        launch_kwargs = {"headless": True}
        if cached_exe:
            launch_kwargs["executable_path"] = cached_exe
        browser = p.chromium.launch(**launch_kwargs)
        try:
            for width, height, mode in (
                (390, 844, "mobile"),
                (820, 844, "medium"),
                (1366, 768, "wide"),
            ):
                context = browser.new_context(viewport={"width": width, "height": height})
                page = context.new_page()

                def _handle_route(route) -> None:
                    url = route.request.url
                    if url.startswith("http://inbox.local/inbox"):
                        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html_text)
                    elif url.startswith("http://inbox.local/static/app.css"):
                        route.fulfill(status=200, content_type="text/css; charset=utf-8", body=css_bytes)
                    elif url.startswith("http://inbox.local/static/app.js"):
                        route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body=js_bytes)
                    elif url.startswith(f"http://inbox.local/api/chat/{conv_id}/messages"):
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(synthetic_messages))
                    elif url.startswith("http://inbox.local/api/inbox/live"):
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(synthetic_live))
                    elif url.startswith("http://inbox.local/api/"):
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "tags": [], "notes": []}))
                    else:
                        route.abort()

                page.route("**/*", _handle_route)
                page.goto(f"http://inbox.local/inbox?focus={conv_id}", wait_until="domcontentloaded")
                page.wait_for_selector("#pk-live-reply-input", state="visible", timeout=5000)

                if mode == "mobile":
                    page.evaluate(
                        "() => { const r = document.getElementById('pancake-inbox-root'); if (r) r.dataset.mobileView = 'chat'; }"
                    )

                metrics = page.evaluate(
                    """() => {
                        const rect = (sel) => {
                            const el = document.querySelector(sel);
                            if (!el) return null;
                            const r = el.getBoundingClientRect();
                            const cs = getComputedStyle(el);
                            return {
                                left: r.left, top: r.top, right: r.right, bottom: r.bottom,
                                width: r.width, height: r.height, display: cs.display,
                                visibility: cs.visibility,
                            };
                        };
                        return {
                            scrollWidth: document.documentElement.scrollWidth,
                            innerWidth: window.innerWidth,
                            innerHeight: window.innerHeight,
                            input: rect('#pk-live-reply-input'),
                            sendBtn: rect('#pk-live-send-btn'),
                            sidebar: rect('.pk-conv-sidebar'),
                            chatMain: rect('.pk-chat-main'),
                            crmPanel: rect('.pk-crm-panel'),
                            channelRail: rect('#pk-channel-rail'),
                        };
                    }"""
                )

                assert metrics["scrollWidth"] <= width + 2, f"{mode} ({width}px) horizontal overflow: {metrics['scrollWidth']}"
                for key in ("input", "sendBtn"):
                    box = metrics[key]
                    assert box is not None, f"{mode}: missing {key}"
                    assert box["width"] > 20 and box["height"] > 20, f"{mode}: {key} collapsed: {box}"
                    assert box["left"] >= -1 and box["right"] <= width + 1, f"{mode}: {key} clipped horizontally: {box}"
                    assert box["top"] >= 0 and box["bottom"] <= height + 1, f"{mode}: {key} clipped vertically: {box} (vh={height})"

                if mode == "wide":
                    assert metrics["channelRail"]["display"] == "none", "Wide default 3-pane should keep channel rail collapsed"
                    assert metrics["sidebar"]["width"] > 200
                    assert metrics["chatMain"]["width"] > 300
                    assert metrics["crmPanel"]["width"] > 200
                    assert metrics["sidebar"]["right"] <= metrics["chatMain"]["left"] + 2
                    assert metrics["chatMain"]["right"] <= metrics["crmPanel"]["left"] + 2

                context.close()
        finally:
            browser.close()
