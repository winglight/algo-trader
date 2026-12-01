"""Local durable command receipts. Keys survive retries; outcomes are never replayed."""

import hashlib
import json
import time
from uuid import uuid4
from .browser_sessions import get_session_store

PROCESS_ID = uuid4().hex


def transaction(app, action):
    with get_session_store(app)._transaction() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS local_automation_commands (id TEXT PRIMARY KEY, owner TEXT NOT NULL, command_key TEXT NOT NULL, digest TEXT NOT NULL, process TEXT NOT NULL, status TEXT NOT NULL, result TEXT, created REAL NOT NULL, UNIQUE(owner, command_key))"
        )
        if "kind" not in {
            row["name"] for row in db.execute("PRAGMA table_info(local_automation_commands)")
        }:
            db.execute(
                "ALTER TABLE local_automation_commands ADD COLUMN kind TEXT NOT NULL DEFAULT ''"
            )
        db.execute(
            "CREATE TABLE IF NOT EXISTS local_automation_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, tool TEXT NOT NULL, status TEXT NOT NULL, at REAL NOT NULL, request_id TEXT NOT NULL)"
        )
        return action(db)


def reserve(app, owner, key, tool, args):
    digest = hashlib.sha256(
        json.dumps([tool, args], sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()

    def action(db):
        row = db.execute(
            "SELECT * FROM local_automation_commands WHERE owner=? AND command_key=?", (owner, key)
        ).fetchone()
        if row:
            if row["digest"] != digest:
                raise ValueError("idempotency_key_conflict")
            return summary(row), False
        if (
            tool == "local_runtime_replay"
            and db.execute(
                "SELECT COUNT(*) FROM local_automation_commands WHERE process=? AND status='running' AND kind=?",
                (PROCESS_ID, tool),
            ).fetchone()[0]
            >= 2
        ):
            raise ValueError("local_replay_capacity_busy")
        if (
            db.execute("SELECT COUNT(*) FROM local_automation_commands").fetchone()[0] >= 2000
            or db.execute(
                "SELECT COALESCE(SUM(LENGTH(result)),0) FROM local_automation_commands"
            ).fetchone()[0]
            >= 256 * 1024 * 1024
        ):
            raise ValueError("command_receipt_capacity_reached")
        identity = uuid4().hex
        db.execute(
            "INSERT INTO local_automation_commands(id,owner,command_key,digest,process,status,result,created,kind) VALUES (?,?,?,?,?,?,?,?,?)",
            (identity, owner, key, digest, PROCESS_ID, "running", None, time.time(), tool),
        )
        return {"id": identity, "status": "running"}, True

    return transaction(app, action)


def summary(row):
    status = row["status"]
    if status == "running" and row["process"] != PROCESS_ID:
        status = "outcome_unknown"
    return {
        "id": row["id"],
        "status": status,
        "result": json.loads(row["result"]) if row["result"] else None,
    }


def finish(app, owner, identity, status, result):
    transaction(
        app,
        lambda db: db.execute(
            "UPDATE local_automation_commands SET status=?, result=? WHERE id=? AND owner=? AND status='running'",
            (status, json.dumps(result, allow_nan=False), identity, owner),
        ),
    )


def command(app, owner, identity):
    def action(db):
        row = db.execute(
            "SELECT * FROM local_automation_commands WHERE id=? AND owner=?", (identity, owner)
        ).fetchone()
        if not row:
            raise ValueError("command_not_found")
        return summary(row)

    return transaction(app, action)


def audit(app, owner, tool, status, request_id):
    def action(db):
        db.execute(
            "INSERT INTO local_automation_audit(owner,tool,status,at,request_id) VALUES (?,?,?,?,?)",
            (owner, tool, status, time.time(), request_id),
        )
        db.execute(
            "DELETE FROM local_automation_audit WHERE id <= (SELECT COALESCE(MAX(id),0)-5000 FROM local_automation_audit)"
        )

    transaction(app, action)


def events(app, owner, before=0):
    def action(db):
        rows = db.execute(
            "SELECT id,tool,status,at,request_id FROM local_automation_audit WHERE owner=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT 51",
            (owner, before, before),
        ).fetchall()
        items = [dict(row) for row in rows[:50]]
        return {"items": items, "nextCursor": items[-1]["id"] if len(rows) > 50 else None}

    return transaction(app, action)
