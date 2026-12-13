"""Commit ordinary broker callbacks before publishing them to subscribers."""
from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
import json
from typing import Any

from .options_journal import _row


def unsolicited_trade_update(payload: Mapping[str, Any]) -> bool:
    """Separate pushed results from query responses using adapter provenance."""
    message = payload.get("message")
    if not isinstance(message, Mapping):
        return True
    source = str(message.get("source") or "")
    if source.startswith(("poll.", "callback_cache.")) or source in {"reconciliation", "snapshot", "alpaca_reconciliation"}:
        return False
    if source in {"execDetailsEvent", "commissionReportEvent"}:
        request_id = message.get("req_id")
        return request_id is None or str(request_id).startswith("-")
    return True


class TradeUpdateJournal:
    def __init__(self, sessions):
        self.sessions = sessions
        self.signals = None

    async def ensure_schema(self) -> None:
        async with self.sessions() as session:
            await session.execute("""CREATE TABLE IF NOT EXISTS broker_trade_callback_head (
                singleton TINYINT PRIMARY KEY,
                event_sequence BIGINT UNSIGNED NOT NULL
            ) ENGINE=InnoDB""")
            await session.execute("""CREATE TABLE IF NOT EXISTS broker_trade_callback (
                event_sequence BIGINT UNSIGNED PRIMARY KEY,
                adapter_id VARCHAR(96) NOT NULL,
                execution_target VARCHAR(128) NULL,
                payload_hash CHAR(64) NOT NULL,
                payload LONGTEXT NOT NULL,
                received_at DATETIME(6) NOT NULL,
                KEY ix_trade_callback_target (execution_target, event_sequence)
            ) ENGINE=InnoDB""")
            await session.execute("""INSERT IGNORE INTO broker_trade_callback_head
                (singleton,event_sequence) VALUES (1,0)""")
            await session.execute("""ALTER TABLE broker_trade_callback
                ADD COLUMN IF NOT EXISTS client_reference VARCHAR(128) GENERATED ALWAYS AS
                  (JSON_VALUE(payload,'$.client_order_id')) PERSISTENT,
                ADD INDEX IF NOT EXISTS ix_trade_callback_client (adapter_id,client_reference,event_sequence)""")

    async def recent_for_client(self, adapter_id: str, client_reference: str):
        async with self.sessions() as session:
            return (await session.execute("""SELECT event_sequence,payload,payload_hash,received_at FROM broker_trade_callback
                WHERE adapter_id=:adapter AND client_reference=:client ORDER BY event_sequence DESC LIMIT 256""",
                {"adapter": adapter_id, "client": client_reference})).mappings().all()

    async def append(self, payload: Mapping[str, Any]) -> int:
        wire = dict(payload)
        data = json.dumps(wire, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        fingerprint = sha256(data.encode()).hexdigest()
        async with self.sessions() as session:
            head = await _row(session, """SELECT event_sequence FROM broker_trade_callback_head
                WHERE singleton=1 FOR UPDATE""", {})
            sequence = head["event_sequence"] + 1
            await session.execute("""INSERT INTO broker_trade_callback
                (event_sequence,adapter_id,execution_target,payload_hash,payload,received_at)
                VALUES (:sequence,:adapter,:target,:hash,:payload,UTC_TIMESTAMP(6))""",
                dict(sequence=sequence, adapter=wire["adapter_id"],
                     target=wire.get("executionTargetId"), hash=fingerprint, payload=data))
            await session.execute("""UPDATE broker_trade_callback_head
                SET event_sequence=:sequence WHERE singleton=1""", {"sequence": sequence})
            if self.signals is not None:
                session.after_commit(lambda: self.signals.notify("runner.trade.callbacks"))
        return sequence

    async def page(self, sequence: int, limit: int = 100) -> list[dict]:
        if sequence < 0 or not 1 <= limit <= 1000:
            raise ValueError("Invalid broker callback page bounds")
        async with self.sessions() as session:
            rows = (await session.execute("""SELECT * FROM broker_trade_callback
                WHERE event_sequence>:after ORDER BY event_sequence LIMIT :limit""",
                {"after": sequence, "limit": limit})).mappings().all()
        result = []
        for row in rows:
            if sha256(row["payload"].encode()).hexdigest() != row["payload_hash"]:
                raise ValueError("Broker callback payload hash mismatch")
            result.append({"sequence": row["event_sequence"], "json_payload": row["payload"],
                           "payload_hash": row["payload_hash"]})
        return result


async def record_and_publish_trade_update(payload, journal, publish) -> None:
    if not unsolicited_trade_update(payload):
        return
    if journal is None:
        await publish("trade_updates", payload)
        return
    sequence = await journal.append(payload)
    native = payload.get("message")
    note = dict(native) if isinstance(native, Mapping) else {}
    await publish("trade_updates", {**payload, "message": {**note, "runner_callback_sequence": sequence}})
