"""Run from bridge with uv run python tests/check_desk_web_parity.py.

Compare current routes against one read-only PostgreSQL snapshot. Never start
workers, post acknowledgments or print chat contents, account IDs or credentials.
"""
import os
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def history_pages(get, cid, limit=100):
    """Walk both APIs in lockstep. Diagnostics must not include message values."""
    seen, cursors = set(), set()
    params = {"limit": limit}
    while True:
        web = get(f"/api/chat/{cid}/messages", params)
        desk = get(f"/api/desk/v1/threads/{cid}/messages", dict(params, mark_read="false"))
        if not web["ok"] or not desk["ok"]:
            raise ValueError("History request failed")
        for key in ("has_more", "next_cursor", "delivery_updates"):
            if web[key] != desk[key]:
                raise ValueError(key)
        for key in ("id", "account_id", "member_count", "peer_kind", "customer_name", "crm_alias",
                    "is_unread", "unread_count", "unread_version"):
            if web["conversation"][key] != desk["conversation"][key]:
                raise ValueError(key)
        if str(web["conversation"]["id"]) != str(cid):
            raise ValueError("Wrong thread")
        for x, y in zip(web["messages"], desk["messages"], strict=True):
            if x["id"] in seen:
                raise ValueError("Duplicate history ID")
            seen.add(x["id"])
            for key in ("id", "external_msg_id", "sender_id", "sender_origin", "sender_name", "created_at",
                        "content_kind", "content_text", "reply_to", "attachments", "media_urls",
                        "delivery_status", "delivery_error", "is_recalled"):
                if x.get(key) != y.get(key):
                    raise ValueError(key)
        cursor = web["next_cursor"]
        if not web["has_more"]:
            if cursor:
                raise ValueError("Unexpected final cursor")
            yield web, desk
            return
        if not web["messages"] or not cursor or cursor in cursors:
            raise ValueError("Invalid history cursor")
        cursors.add(cursor)
        yield web, desk
        params["before"] = cursor


def main() -> None:
    if not __debug__:
        raise RuntimeError("List verification requires assertions enabled")
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"
    from app.api import app
    from app.config import settings
    from app.db import SessionLocal, get_db

    with SessionLocal() as db:
        if db.get_bind().dialect.name != "postgresql" or not settings.admin_api_token:
            raise RuntimeError("Requires local PostgreSQL and configured admin authentication")
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        if db.scalar(text("SHOW transaction_read_only")) != "on":
            raise RuntimeError("Expected a read-only transaction")
        app.dependency_overrides[get_db] = lambda: db
        # Deliberately skip lifespan: no background sync or account workers.
        client = TestClient(app, headers={"Authorization": "Bearer " + settings.admin_api_token},
                            raise_server_exceptions=False)

        def get(path, params=None):
            response = client.get(path, params=params, follow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError(f"Unexpected HTTP {response.status_code}")
            return response.json()

        try:
            threads = {}
            for label, query in [
                ("all", {}), ("zalo", {"channel": "ZALO"}),
                ("person", {"peer": "PERSON"}), ("search", {"q": "Citilap"}),
            ]:
                params = dict(query, limit=60)
                seen = set()
                while True:
                    web = get("/api/inbox/live", params)
                    desk = get("/api/desk/v1/threads", params)
                    for key in ("total", "has_more", "next_cursor", "who_counts"):
                        assert web[key] == desk[key], key
                    for a, b in zip(web["conversations"], desk["threads"], strict=True):
                        assert a["id"] not in seen, "Duplicate ID"
                        seen.add(a["id"])
                        for key in ("id", "is_unread", "unread_count", "last_message_text", "last_message_id",
                                    "unread_version", "capabilities", "send_block_reason", "account_id",
                                    "peer_kind", "has_unresolved_send"):
                            assert a[key] == b[key], key
                        if label == "zalo":
                            threads[a["id"]] = a["messages_count"]
                    if not web["has_more"]:
                        break
                    assert web["conversations"] and web["next_cursor"], "Cursor stopped advancing"
                    params["cursor"] = web["next_cursor"]
                assert len(seen) == web["total"], "Incomplete list"
                print(label, len(seen))
            pages = messages = 0
            for cid, expected in threads.items():
                count = 0
                for web, _ in history_pages(get, cid):
                    pages += 1
                    count += len(web["messages"])
                if count != expected:
                    raise ValueError("Incomplete Zalo history")
                messages += count
            print("Matching Zalo threads, pages, messages", len(threads), pages, messages)
        finally:
            client.close()
            app.dependency_overrides.pop(get_db, None)
            db.rollback()


if __name__ == "__main__":
    main()
