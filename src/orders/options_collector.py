"""At-least-once Runner delivery into the Orders raw and financial authority."""

import asyncio
import logging
from base64 import b64decode

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage, JournalQuery
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.broker.ib_native_notices import ib_pending_identity

from .options_inbox import OptionEventInbox
from .options_ownership import payload, rows
from .options_store import lock_account, row


LOGGER = logging.getLogger(__name__)


class OptionJournalCollector:
    def __init__(self, session_factory, client, guard):
        self.sessions, self.client, self.guard = session_factory, client, guard
        self.inbox = OptionEventInbox(session_factory)
        self._after_account = ""
        self.account_fees = None

    async def _cursor(self, session, target):
        await session.execute("""INSERT INTO option_broker_feed_cursor (account_key) VALUES (:key)
            ON DUPLICATE KEY UPDATE account_key=account_key""", {"key": account_key(target)})
        return await row(session, "SELECT * FROM option_broker_feed_cursor WHERE account_key=:key", {"key": account_key(target)})

    async def ingest(self, page: JournalPage):
        """Raw copy, normalization, source receipt and delivery cursor commit together."""
        page = JournalPage.model_validate(page.model_dump(mode="json"))
        target, key = page.context, account_key(page.context)
        async with self.sessions() as session:
            account = await lock_account(session, target)
            cursor = await self._cursor(session, target)
            require(page.after_sequence <= cursor["consumed_sequence"], "JOURNAL_GAP", "Runner page skipped unconsumed events.")
            for event in page.events:
                wire = event.model_dump(mode="json")
                previous = await row(session, "SELECT * FROM option_broker_feed_event WHERE account_key=:key AND source_sequence=:sequence",
                    {"key": key, "sequence": event.sequence})
                if previous:
                    require(previous["event_id"] == event.event_id and digest(payload(previous["payload"])) == digest(wire),
                            "JOURNAL_INTEGRITY_CONFLICT", "Previously consumed broker evidence changed.")
                    continue
                require(event.sequence == cursor["consumed_sequence"] + 1, "JOURNAL_GAP", "Broker event delivery is not contiguous.")
                local_id, runner_id = None, None
                if event.kind == "RAW":
                    duplicate = await row(session, """SELECT event_id FROM option_broker_feed_event
                        WHERE account_key=:key AND event_kind='RAW' AND runner_receipt_id=:raw LIMIT 1""",
                        {"key": key, "raw": event.raw.receipt_id})
                    require(duplicate is None, "RAW_IDENTITY_CONFLICT", "A Runner receipt cannot acquire a second raw identity.")
                    result = await self.inbox.receive_in_transaction(session, event.raw.observed_target, account,
                        source=event.raw.source, raw_payload=b64decode(event.raw.raw_payload_base64, validate=True), native_event_id=event.raw.native_event_id)
                    local_id, runner_id = result["receipt_id"], event.raw.receipt_id
                    # ApiPending has no financial status. Its scoped identity
                    # can be retained immediately instead of blocking known
                    # executions while asynchronous normalization catches up.
                    notice = ib_pending_identity(dict(source=event.raw.source,
                        raw_payload=b64decode(event.raw.raw_payload_base64, validate=True)), event.raw.observed_target)
                    if notice is not None:
                        await self.inbox.stage_in_transaction(session, target, local_id, notice)
                elif event.kind == "NORMALIZED":
                    original = await row(session, """SELECT f.local_receipt_id,r.raw_hash FROM option_broker_feed_event f
                        JOIN option_order_raw_inbox r ON r.receipt_id=f.local_receipt_id WHERE f.account_key=:key
                        AND f.event_kind='RAW' AND f.runner_receipt_id=:raw""", {"key": key, "raw": event.receipt_id})
                    require(original is not None and original["raw_hash"] == event.raw_hash,
                            "RAW_IDENTITY_CONFLICT", "Normalization requires the same previously received raw bytes.")
                    local_id, runner_id = original["local_receipt_id"], event.receipt_id
                    await self.inbox.stage_in_transaction(session, target, local_id, event.fact)
                await session.execute("""INSERT INTO option_broker_feed_event
                    (account_key,source_sequence,event_id,event_kind,runner_receipt_id,local_receipt_id,payload)
                    VALUES (:key,:sequence,:event,:kind,:runner,:local,:payload)""",
                    {"key": key, "sequence": event.sequence, "event": event.event_id, "kind": event.kind,
                     "runner": runner_id, "local": local_id, "payload": canonical_bytes(wire).decode()})
                cursor["consumed_sequence"] = event.sequence
            await session.execute("UPDATE option_broker_feed_cursor SET consumed_sequence=:sequence WHERE account_key=:key",
                {"key": key, "sequence": cursor["consumed_sequence"]})
            return cursor["consumed_sequence"]

    async def replay(self, target, *, limit=100):
        require(type(limit) is int and 1 <= limit <= 100, "PAGE_INVALID", "Replay must use a bounded batch.")
        key = account_key(target)
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, target)
            async def batch(after):
                return await rows(session, """SELECT receipt_id,receive_sequence FROM option_order_raw_inbox
                    WHERE account_key=:key AND processing_state='PENDING' AND receive_sequence>:after
                    ORDER BY receive_sequence LIMIT :limit""", {"key": key, "after": after, "limit": limit})
            candidates = await batch(cursor["replay_sequence"])
            if not candidates:
                candidates = await batch(0)
        results = [await self.inbox.apply(target, item["receipt_id"]) for item in candidates]
        async with self.sessions() as session:
            await lock_account(session, target)
            # This is fairness progress, not proof that earlier events applied.
            await session.execute("UPDATE option_broker_feed_cursor SET replay_sequence=:sequence WHERE account_key=:key",
                {"key": key, "sequence": candidates[-1]["receive_sequence"] if candidates else 0})
        return results

    async def collect(self, target, *, limit=100):
        if self.client is None or self.guard is None:
            raise OptionDomainError("BROKER_JOURNAL_UNAVAILABLE", "Scoped Runner transport is required.", status=503)
        await self.guard.guard(target)
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, target)
        query = JournalQuery(context=target, after_sequence=cursor["consumed_sequence"], limit=limit)
        page = await self.client.option_journal_events(query)
        require(page.context == target and page.after_sequence == query.after_sequence and len(page.events) <= limit,
                "BROKER_OPTIONS_RESPONSE_INVALID", "Runner changed the requested feed scope or cursor.")
        consumed = await self.ingest(page)
        applied = await self.replay(target, limit=limit)
        if self.account_fees is not None:
            try:
                await self.account_fees.collect(target, limit=limit)
            except OptionDomainError as exc:
                LOGGER.debug("Option account fees await source: %s", exc.code)
            except Exception:
                LOGGER.exception("Option account fee collection failed")
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, target)
            pending = await row(session, """SELECT COUNT(*) AS n FROM option_order_raw_inbox
                WHERE account_key=:key AND processing_state<>'APPLIED'""", {"key": account_key(target)})
        await self.guard.guard(target)
        return {"context": target.model_dump(mode="json"), "consumed_sequence": max(consumed, cursor["consumed_sequence"]),
            "observed_runner_head": page.head_sequence, "has_more": cursor["consumed_sequence"] < page.head_sequence,
            "replayed_receipts": len(applied), "unresolved_receipts": pending["n"], "replay_sequence": cursor["replay_sequence"]}


    async def run_once(self):
        """One bounded pass over persisted account scopes, including late facts.

        Lease expiry ends write authority, not financial evidence consumption.
        The latest retained generation is only a candidate: collect() still
        requires the current Runner guard before and after acquiring evidence.
        """
        async with self.sessions() as session:
            accounts = await rows(session, """SELECT a.account_key,a.broker,a.environment,a.account_id,
                l.profile_id,l.context_generation FROM option_order_account a
                JOIN option_writer_lease l ON l.session_id=(
                    SELECT candidate.session_id FROM option_writer_lease candidate
                    WHERE candidate.account_key=a.account_key
                    ORDER BY candidate.context_generation DESC,candidate.updated_at DESC,candidate.session_id LIMIT 1)
                WHERE a.account_key>:after ORDER BY a.account_key LIMIT 100""", {"after": self._after_account})
        results = []
        for account in accounts:
            target = ExecutionTarget(broker=account["broker"], environment=account["environment"],
                account_id=account["account_id"], profile_id=account["profile_id"],
                expected_generation=account["context_generation"])
            try:
                results.append(await self.collect(target, limit=100))
            except OptionDomainError as exc:
                # Inactive/fenced accounts never fall back to another profile.
                LOGGER.debug("Option journal account %s awaits context/source: %s", account["account_key"], exc.code)
            except Exception:
                LOGGER.exception("Option journal account %s collection failed", account["account_key"])
        self._after_account = accounts[-1]["account_key"] if len(accounts) == 100 else ""
        return results

    async def run(self):
        while True:
            try:
                await self.run_once()
            except Exception:
                LOGGER.exception("Option journal collection pass failed")
            await asyncio.sleep(1)
