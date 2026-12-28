"""Disposable no-network connector process for P0.2 tests. Not a production entry point."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.connector_contract import RelayLeaseCommand, RelayReceipt  # noqa: E402


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def emit(value):
    print(canonical(value), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--uin", required=True)
    parser.add_argument("--worker-prefix", required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args()
    if os.environ.get("CITILAP_P02_FIXTURE_ONLY") != "1" or not args.uin.isdecimal():
        raise SystemExit("fixture-only")
    account = f"acc_zalo_{args.uin}"
    args.journal.mkdir(parents=True, exist_ok=True)
    owner = args.journal / f"{account}.owner"
    try:
        fd = os.open(owner, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        emit({"ok": False, "error": "OWNER_EXISTS"})
        return
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))
    db = None
    try:
        db = sqlite3.connect(args.journal / f"{account}.sqlite")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS inbound (
              sequence INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL,
              payload TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS executed (
              task_id TEXT PRIMARY KEY, command TEXT NOT NULL, receipt TEXT NOT NULL
            );
        """)
        db.commit()
        emit({"ok": True, "pid": os.getpid(), "account_id": account})
        for line in sys.stdin:
            try:
                req = json.loads(line)
                op = req["op"]
                if op == "stop":
                    emit({"ok": True})
                    break
                if op == "receive":
                    body = req["message"]
                    if (
                        req["account_id"] != account or body["threadId"] != args.target
                        or not isinstance(body["msgId"], str) or not body["msgId"]
                    ):
                        raise ValueError("INBOUND_SCOPE_MISMATCH")
                    body_json = canonical(body)
                    old = db.execute("SELECT payload FROM inbound WHERE message_id=?", (body["msgId"],)).fetchone()
                    if old and old[0] != body_json:
                        raise ValueError("EVENT_ID_CONFLICT")
                    if not old:
                        db.execute("INSERT INTO inbound(message_id,payload) VALUES(?,?)", (body["msgId"], body_json))
                        db.commit()
                    emit({"ok": True, "new": not old})
                elif op == "drain":
                    rows = db.execute("SELECT payload FROM inbound WHERE acknowledged=0 ORDER BY sequence").fetchall()
                    emit({"ok": True, "messages": [json.loads(row[0]) for row in rows]})
                elif op == "ack":
                    if req["account_id"] != account:
                        raise ValueError("ACK_SCOPE_MISMATCH")
                    ids = req["message_ids"]
                    if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
                        raise ValueError("ACK_INVALID")
                    with db:
                        for mid in ids:
                            cur = db.execute("UPDATE inbound SET acknowledged=1 WHERE message_id=?", (mid,))
                            if cur.rowcount != 1:
                                raise ValueError("ACK_UNKNOWN_ID")
                    emit({"ok": True})
                elif op == "execute":
                    command = RelayLeaseCommand.model_validate(req["command"])
                    if (
                        not command.matches_connection(account_id=account, uin=args.uin, worker_prefix=args.worker_prefix)
                        or command.raw_thread_id != args.target or command.is_group
                    ):
                        raise ValueError("COMMAND_SCOPE_MISMATCH")
                    wire = canonical(command.model_dump())
                    old = db.execute("SELECT command,receipt FROM executed WHERE task_id=?", (command.task_id,)).fetchone()
                    if old:
                        if old[0] != wire:
                            raise ValueError("COMMAND_REPLAY_CONFLICT")
                        emit({"ok": True, "replayed": True, "receipt": json.loads(old[1])})
                        continue
                    # This is a fixture receipt, NEVER a channel send. Commit before
                    # returning so losing the pipe/Bridge response cannot execute twice.
                    receipt = RelayReceipt(
                        uin=command.uin, task_id=command.task_id,
                        task_lease_generation=command.task_lease_generation,
                        account_lock_generation=command.account_lock_generation,
                        outcome="SUCCEEDED", external_msg_id=f"fixture-{command.task_id}",
                    )
                    db.execute("INSERT INTO executed VALUES(?,?,?)",
                               (command.task_id, wire, canonical(receipt.model_dump())))
                    db.commit()
                    emit({"ok": True, "replayed": False, "receipt": receipt.model_dump()})
                elif op == "status":
                    emit({"ok": True, "pid": os.getpid(), "account_id": account,
                          "received": db.execute("SELECT COUNT(*) FROM inbound").fetchone()[0],
                          "unacked": db.execute("SELECT COUNT(*) FROM inbound WHERE acknowledged=0").fetchone()[0],
                          "executions": db.execute("SELECT COUNT(*) FROM executed").fetchone()[0]})
                else:
                    raise ValueError("UNKNOWN_OP")
            except (KeyError, TypeError, ValueError):
                db.rollback()
                emit({"ok": False, "error": "REQUEST_REJECTED"})
    finally:
        if db is not None:
            db.close()
        owner.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
