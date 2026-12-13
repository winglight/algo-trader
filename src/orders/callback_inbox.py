"""Durable handoff from Runner's retained callbacks to the Orders ledger."""

import asyncio
import logging

from ati_shared_sdk.common.broker.trade_callbacks import RetainedTradeCallback, TradeCallbackPage
from ati_shared_sdk.common.change_workers import run_change_worker

from .options_store import row

LOGGER = logging.getLogger(__name__)
PAGE_SIZE = 100


class CallbackInbox:
    def __init__(self, sessions, runner, apply, signals):
        self.sessions = sessions
        self.runner = runner
        self.apply = apply
        self.signals = signals

    async def ensure_schema(self):
        async with self.sessions() as session:
            await session.execute("""CREATE TABLE IF NOT EXISTS order_broker_callback_cursor (
                singleton TINYINT PRIMARY KEY,
                consumed_sequence BIGINT UNSIGNED NOT NULL
            ) ENGINE=InnoDB""")
            await session.execute("""CREATE TABLE IF NOT EXISTS order_broker_callback_inbox (
                sequence_id BIGINT UNSIGNED PRIMARY KEY,
                json_payload LONGTEXT NOT NULL,
                payload_hash CHAR(64) NOT NULL,
                applied_at DATETIME(6) NULL,
                KEY ix_order_callback_pending (applied_at, sequence_id)
            ) ENGINE=InnoDB""")
            await session.execute("INSERT IGNORE INTO order_broker_callback_cursor VALUES (1,0)")

    async def consume(self, page: TradeCallbackPage):
        async with self.sessions() as session:
            cursor = await row(session, "SELECT consumed_sequence FROM order_broker_callback_cursor WHERE singleton=1 FOR UPDATE", {})
            consumed = cursor["consumed_sequence"]
            if page.after > consumed:
                raise ValueError("Retained callbacks have an unconsumed gap")
            for item in page.items:
                params = {"sequence": item.sequence, "payload": item.json_payload, "hash": item.payload_hash}
                if item.sequence <= consumed:
                    retained = await row(session, "SELECT payload_hash FROM order_broker_callback_inbox WHERE sequence_id=:sequence", params)
                    if retained is None or retained["payload_hash"] != item.payload_hash:
                        raise ValueError("Previously ingested broker callback changed")
                    continue
                await session.execute("""INSERT INTO order_broker_callback_inbox (sequence_id,json_payload,payload_hash)
                    VALUES (:sequence,:payload,:hash)""", params)
                consumed = item.sequence
            await session.execute("UPDATE order_broker_callback_cursor SET consumed_sequence=:head WHERE singleton=1", {"head": consumed})
        return consumed

    async def collect(self):
        async with self.sessions() as session:
            cursor = await row(session, "SELECT consumed_sequence FROM order_broker_callback_cursor WHERE singleton=1", {})
        after = cursor["consumed_sequence"]
        while True:
            page = await self.runner.retained_trade_callbacks(after, PAGE_SIZE)
            after = await self.consume(page)
            if len(page.items) < PAGE_SIZE:
                return

    async def replay(self):
        after = 0
        while True:
            async with self.sessions() as session:
                candidates = (await session.execute("""SELECT sequence_id FROM order_broker_callback_inbox
                    WHERE applied_at IS NULL AND sequence_id>:after ORDER BY sequence_id LIMIT :size""",
                    {"after": after, "size": PAGE_SIZE})).mappings().all()
            for candidate in candidates:
                after = candidate["sequence_id"]
                try:
                    await self._apply_one(after)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Retained broker callback %s is pending", after)
            if len(candidates) < PAGE_SIZE:
                return

    async def _apply_one(self, sequence):
        async with self.sessions() as session:
            pending = await row(session, """SELECT json_payload,payload_hash,applied_at FROM order_broker_callback_inbox
                WHERE sequence_id=:sequence FOR UPDATE""", {"sequence": sequence})
            if pending is None or pending["applied_at"] is not None:
                return
            value = RetainedTradeCallback(sequence=sequence, json_payload=pending["json_payload"], payload_hash=pending["payload_hash"])
            # Holds only the delivery row. Financial effects are retained by
            # the native Orders path before the callback can be acknowledged.
            if await self.apply(value.payload()):
                await session.execute("UPDATE order_broker_callback_inbox SET applied_at=UTC_TIMESTAMP(6) WHERE sequence_id=:sequence",
                    {"sequence": sequence})

    async def run(self):
        async def advance(subjects):
            try:
                if subjects is None:
                    await self.collect()
            finally:
                await self.replay()

        await run_change_worker(self.signals, advance,
            topics={"runner.trade.callbacks", "orders.cash.record", "orders.callback.deferred"},
            registry_services={"broker-runner"}, logger=LOGGER)
