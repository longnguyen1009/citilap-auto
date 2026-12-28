"""Synthetic, local only. No lifespan, delivery worker, browser, or provider."""
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from threading import Barrier
from time import perf_counter

import pytest
from fastapi import BackgroundTasks
from sqlalchemy.orm import Session

from app.api.routes_desk import DeskZaloPushRequest, desk_sync_events_endpoint, desk_zalo_push_events_endpoint
from app.core.desk_collab import DeskPrincipal
from app.core.desk_sync import get_latest_sync_cursor
from app.core.models import Account, ExternalConnection, Message
from app.core.realtime_bus import get_sse_metrics, subscribe_inbox_events, unsubscribe_inbox_events


def _stats(values):
    ordered = sorted(values)
    return [round(ordered[ceil(len(values)*p/100)-1], 2) for p in (50, 95, 99, 100)]


@pytest.mark.parametrize("clients", [2, 5, 10])
def test_p37_load(db_session, clients):
    db = db_session
    engine = db.get_bind()
    uid = "9070037"
    account = "acc_zalo_" + uid
    db.add(Account(id=account, name="Fixture", channel_type="ZALO", messenger_mode="HUMAN_ONLY", status="ACTIVE"))
    db.add(ExternalConnection(id="fixture37", connector_type="zalo_ctdozlite", external_id=uid,
                              enabled=True, account_id=account, label="Fixture", status="CONNECTED",
                              meta_json='{"relay_mode":true}'))
    db.commit()
    host = DeskPrincipal("host", "host", "Host", "OWNER", "fixture", is_master_token=True)
    sales = [DeskPrincipal(str(i), str(i), "Sale", "SALE", "fixture", allowed_account_ids=(account,),
                           account_scope_restricted=True, permissions={"view": True}) for i in range(clients)]

    def push(n):
        payload = DeskZaloPushRequest.model_validate({"uin": uid, "messages": [
            {"threadId": "111337", "threadName": "Fixture", "msgId": str(70000+n), "text": f"fixture {n}",
             "ts": 1798000000000+n*1000}
        ]})
        started = perf_counter()
        result = desk_zalo_push_events_endpoint(payload, BackgroundTasks(), host, db)
        assert result["acked_msg_ids"] == [str(70000+n)] and not result["rejected_items"]
        return (perf_counter()-started)*1000

    gate = Barrier(clients, timeout=10)

    def read(principal):
        gate.wait()
        with Session(engine) as reader:
            page = desk_sync_events_endpoint(cursor, 200, "", "", "", principal, reader)
            assert not page["resync_required"] and page["next_cursor"] == latest
            assert sum(ev["event_type"] == "message.created" for ev in page["events"]) == 1
            assert all(ev["account_id"] == account for ev in page["events"])
            return [ev["cursor"] for ev in page["events"]]

    base = get_sse_metrics()["active_subscribers"]
    cursor = get_latest_sync_cursor(db)
    ack, delta, recovery = [], [], []
    with ThreadPoolExecutor(max_workers=clients) as pool:
        for n in range(201):
            # 100 normal groups, then 100 disconnected groups. Lose every tenth ACK.
            offline = n > 100
            subs = [] if offline else [subscribe_inbox_events() for _ in sales]
            try:
                elapsed = push(n)
                if offline and n % 10 == 0:
                    push(n)
                latest = get_latest_sync_cursor(db)
                assert latest > cursor
                db.rollback()
                started = perf_counter()
                if offline:
                    subs.extend(subscribe_inbox_events() for _ in sales)
                else:
                    for _, sub in subs:
                        assert sub.get(timeout=2)["cursor"] > cursor
                assert get_sse_metrics()["active_subscribers"] == base + clients
                pages = list(pool.map(read, sales))
                duration = (perf_counter()-started)*1000
                assert pages[0] and pages[0][-1] <= latest
                assert pages[0] == sorted(set(pages[0])) and pages[0][0] > cursor
                assert all(page == pages[0] for page in pages)
                cursor = latest
                if not n:
                    cold = (round(elapsed, 2), round(duration, 2))
                else:
                    ack.append(elapsed)
                    if offline:
                        recovery.append(duration)
                    else:
                        delta.append(duration)
            finally:
                for sub_id, _ in subs:
                    unsubscribe_inbox_events(sub_id)
            assert get_sse_metrics()["active_subscribers"] == base
    rows = db.query(Message).filter_by(account_id=account).all()
    assert len(rows) == 201 and len({row.external_msg_id for row in rows}) == 201
    assert {row.content_text for row in rows} == {f"fixture {n}" for n in range(201)}
    print("P37", clients, "cold", cold, "ack", _stats(ack), "sync", _stats(delta), "resume", _stats(recovery))
