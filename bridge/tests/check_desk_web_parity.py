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


def main() -> None:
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
            sample = []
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
                        if label == "zalo" and a["messages_count"] and len(sample) < 10:
                            sample.append(a["id"])
                    if not web["has_more"]:
                        break
                    assert web["conversations"] and web["next_cursor"], "Cursor stopped advancing"
                    params["cursor"] = web["next_cursor"]
                assert len(seen) == web["total"], "Incomplete list"
                print(label, len(seen))
            for cid in sample:
                a = get(f"/api/chat/{cid}/messages")
                b = get(f"/api/desk/v1/threads/{cid}/messages", {"mark_read": "false"})
                for key in ("has_more", "next_cursor", "delivery_updates"):
                    assert a[key] == b[key], key
                for x, y in zip(a["messages"], b["messages"], strict=True):
                    for key in ("id", "content_text", "created_at", "media_urls", "delivery_status", "delivery_error"):
                        assert x[key] == y[key], key
                    assert x.get("attachments", []) == y.get("attachments", []), "attachments"
            print("Matching Zalo history windows", len(sample))
        finally:
            client.close()
            app.dependency_overrides.pop(get_db, None)
            db.rollback()


if __name__ == "__main__":
    main()
