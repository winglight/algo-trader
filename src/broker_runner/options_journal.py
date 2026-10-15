"""Runner-owned raw evidence and append-only recoverable delivery journal.

These rows are provenance, not a second financial fill authority. Native
collectors must commit redacted raw bytes before attempting normalization.
"""

from base64 import b64encode
from datetime import timezone
from hashlib import sha256
from uuid import uuid4

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage, JournalQuery, JOURNAL_EVENT, SourceWatermark, journal_event_id
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import BROKER_FACT


async def _row(session, sql, params):
    value = (await session.execute(sql, params)).mappings().first()
    return dict(value) if value is not None else None


def _payload(value):
    return strict_json_loads(value) if isinstance(value, (str, bytes)) else value


class RunnerOptionJournal:
    def __init__(self, session_factory):
        self.sessions = session_factory
        self.signals = None

    async def _verify_observed_scope(self, session, target):
        # Delayed native facts may belong to a retired connection. They cannot
        # acquire current write authority, but must not be discarded as fills.
        proof = await _row(session, """SELECT a.account_id FROM option_broker_account_identity a
            JOIN option_broker_connection c ON c.account_id=a.account_id
            WHERE a.account_id=:account AND a.broker=:broker AND a.environment=:environment
            AND c.profile_id=:profile AND c.generation=:generation LIMIT 1""",
            {"account": target.account_id, "broker": target.broker, "environment": target.environment,
             "profile": target.profile_id, "generation": target.expected_generation})
        require(proof is not None, "BROKER_EVIDENCE_SCOPE_UNKNOWN", "Evidence requires an independently verified connection scope.")

    async def _lock(self, session, target):
        await session.execute("""INSERT INTO broker_option_journal_account (account_key,account_id,broker,environment)
            VALUES (:key,:account,:broker,:environment) ON DUPLICATE KEY UPDATE account_key=account_key""",
            {"key": account_key(target), "account": target.account_id, "broker": target.broker, "environment": target.environment})
        record = await _row(session, "SELECT * FROM broker_option_journal_account WHERE account_key=:key FOR UPDATE", {"key": account_key(target)})
        # Do not establish a repeatable-read snapshot before waiting for this
        # lock: a subsequent raw SELECT could otherwise miss a committed
        # normalization and append its delivery event again.
        await self._verify_observed_scope(session, target)
        require((record["account_id"], record["broker"], record["environment"]) == (target.account_id, target.broker, target.environment),
                "EXECUTION_TARGET_CHANGED", "Journal stable account identity differs.")
        return record

    async def _append(self, session, target, account, body):
        sequence = account["event_sequence"] + 1
        require(sequence <= 2**53 - 1, "SEQUENCE_EXHAUSTED", "Runner journal sequence exhausted.")
        clock = await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
        wire = {**body, "sequence": sequence, "created_at": utc_string(clock["now"].replace(tzinfo=timezone.utc))}
        wire["event_id"] = journal_event_id(target, wire)
        event = JOURNAL_EVENT.validate_python(wire)
        await session.execute("""INSERT INTO broker_option_event_outbox
            (event_id,account_key,event_sequence,event_kind,payload,created_at)
            VALUES (:id,:key,:sequence,:kind,:payload,:now)""",
            {"id": event.event_id, "key": account_key(target), "sequence": sequence, "kind": event.kind,
             "payload": canonical_bytes(event.model_dump(mode="json")).decode(), "now": clock["now"]})
        await session.execute("UPDATE broker_option_journal_account SET event_sequence=:sequence WHERE account_key=:key",
            {"key": account_key(target), "sequence": sequence})
        account["event_sequence"] = sequence
        if self.signals is not None:
            session.after_commit(lambda: self.signals.notify('runner.options.journal', account_key(target)))
        return event

    async def receive(self, target: ExecutionTarget, *, source: str, raw_payload: bytes, native_event_id: str | None = None):
        target = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        async with self.sessions() as session:
            account = await self._lock(session, target)
            return await self.receive_in_transaction(session, target, account, source=source, raw_payload=raw_payload, native_event_id=native_event_id)

    async def receive_in_transaction(self, session, target, account, *, source, raw_payload, native_event_id=None):
        """Caller holds the stable account lock; used for retained page promotion."""
        require(account["account_key"] == account_key(target), "EXECUTION_TARGET_CHANGED", "Raw promotion changed its account.")
        require(type(raw_payload) is bytes and 0 < len(raw_payload) <= 8 * 1024 * 1024,
                "RAW_PAYLOAD_INVALID", "An original bounded redacted byte payload is required.")
        require(type(source) is str and source == source.strip() and 0 < len(source) <= 128 and
                (native_event_id is None or (type(native_event_id) is str and native_event_id == native_event_id.strip() and 0 < len(native_event_id) <= 128)),
                "RAW_REFERENCE_INVALID", "Raw source references must be exact bounded strings.")
        await self._verify_observed_scope(session, target)
        receipt_id, raw_hash = "br_" + uuid4().hex, sha256(raw_payload).hexdigest()
        await session.execute("""INSERT INTO broker_option_raw_event
            (receipt_id,account_key,source,native_event_id,observed_target,raw_payload,raw_hash,received_at)
            VALUES (:id,:key,:source,:native,:target,:raw,:hash,UTC_TIMESTAMP(6))""",
            {"id": receipt_id, "key": account_key(target), "source": source, "native": native_event_id,
             "target": canonical_bytes(target.model_dump(mode="json")).decode(), "raw": raw_payload, "hash": raw_hash})
        event = await self._append(session, target, account, {"kind": "RAW", "raw": {
            "receipt_id": receipt_id, "source": source, "native_event_id": native_event_id,
            "observed_target": target.model_dump(mode="json"), "raw_payload_base64": b64encode(raw_payload).decode("ascii"), "raw_hash": raw_hash}})
        await session.execute("""INSERT INTO broker_option_normalization_attempt
            (receipt_id,account_key,source_sequence,reason) VALUES (:id,:key,:sequence,'UNPROCESSED')""",
            {"id": receipt_id, "key": account_key(target), "sequence": event.sequence})
        return event

    async def normalize(self, target, receipt_id, fact):
        async with self.sessions() as session:
            account = await self._lock(session, target)
            await self.normalize_in_transaction(session, target, account, receipt_id, fact)

    async def normalize_in_transaction(self, session, target, account, receipt_id, fact):
        """Caller holds the account lock through binding recheck and commit."""
        require(account["account_key"] == account_key(target), "EXECUTION_TARGET_CHANGED", "Normalization changed its locked account.")
        fact = BROKER_FACT.validate_python(fact.model_dump(mode="json") if hasattr(fact, "model_dump") else fact)
        wire, content = fact.model_dump(mode="json"), digest(fact.model_dump(mode="json"))
        raw = await _row(session, "SELECT * FROM broker_option_raw_event WHERE account_key=:key AND receipt_id=:id",
            {"key": account_key(target), "id": receipt_id})
        require(raw is not None, "RAW_RECEIPT_NOT_FOUND", "Raw receipt was not found in this account.")
        require(sha256(raw["raw_payload"]).hexdigest() == raw["raw_hash"], "RAW_AUTHORITY_CONFLICT", "Original broker bytes changed.")
        if raw["normalized_hash"] is not None:
            require(raw["normalized_hash"] == content == digest(_payload(raw["normalized"])),
                    "RAW_NORMALIZATION_CONFLICT", "A retained raw interpretation cannot change.")
            return
        await session.execute("""UPDATE broker_option_raw_event SET normalized=:fact,normalized_hash=:hash,
            correlation_state='NORMALIZED' WHERE receipt_id=:id""", {"id": receipt_id, "fact": canonical_bytes(wire).decode(), "hash": content})
        # A new delivery event is mandatory even if the RAW record was
        # consumed hours earlier. Updating only the raw row loses this fact.
        await self._append(session, target, account, {"kind": "NORMALIZED", "receipt_id": receipt_id,
            "raw_hash": raw["raw_hash"], "fact": wire})
        await session.execute("""UPDATE broker_option_normalization_attempt SET reason='NORMALIZED',observed_at=UTC_TIMESTAMP(6)
            WHERE receipt_id=:id""", {"id": receipt_id})

    async def watermark(self, target, evidence: SourceWatermark):
        async with self.sessions() as session:
            account = await self._lock(session, target)
            await self.watermark_in_transaction(session, target, account, evidence)

    async def watermark_in_transaction(self, session, target, account, evidence):
        """Caller holds the account lock while advancing its native cursor."""
        require(account["account_key"] == account_key(target), "EXECUTION_TARGET_CHANGED", "Watermark changed its locked account.")
        evidence = SourceWatermark.model_validate(evidence.model_dump(mode="json"))
        wire, key = evidence.model_dump(mode="json"), account_key(target)
        identity = digest([key, evidence.source, evidence.dataset, evidence.source_ref])
        clock = await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
        require(utc_datetime(evidence.reconciled_at).replace(tzinfo=None) <= clock["now"],
                "SOURCE_RANGE_INVALID", "A source cannot claim reconciliation from the future.")
        prior = await _row(session, "SELECT * FROM broker_option_watermark WHERE watermark_id=:id", {"id": identity})
        if prior:
            require(prior["payload_hash"] == digest(wire) == digest(_payload(prior["payload"])),
                    "SOURCE_WATERMARK_CONFLICT", "One source observation cannot change its range or completeness.")
            return
        await session.execute("""INSERT INTO broker_option_watermark
            (watermark_id,account_key,source,dataset,source_ref,payload,payload_hash,captured_through_sequence)
            VALUES (:id,:key,:source,:dataset,:ref,:payload,:hash,:sequence)""",
            {"id": identity, "key": key, "source": evidence.source, "dataset": evidence.dataset, "ref": evidence.source_ref,
             "payload": canonical_bytes(wire).decode(), "hash": digest(wire), "sequence": account["event_sequence"]})
        await self._append(session, target, account, {"kind": "WATERMARK", "watermark": wire,
                "captured_through_sequence": account["event_sequence"]})

    async def page(self, query: JournalQuery) -> JournalPage:
        query = JournalQuery.model_validate(query.model_dump(mode="json"))
        async with self.sessions() as session:
            # Journal pages are immutable reads. A repeatable-read snapshot
            # keeps the head and its events coherent without blocking native
            # callbacks behind the journal's writer lock.
            key = account_key(query.context)
            account = await _row(session, "SELECT * FROM broker_option_journal_account WHERE account_key=:key", {"key": key})
            await self._verify_observed_scope(session, query.context)
            if account is None:
                require(query.after_sequence == 0, "JOURNAL_CURSOR_INVALID", "Cursor is ahead of the durable journal.")
                return JournalPage(context=query.context, after_sequence=0, head_sequence=0,
                    next_sequence=0, has_more=False, events=[])
            require((account["account_id"], account["broker"], account["environment"]) ==
                (query.context.account_id, query.context.broker, query.context.environment),
                "EXECUTION_TARGET_CHANGED", "Journal stable account identity differs.")
            head = account["event_sequence"]
            require(query.after_sequence <= head, "JOURNAL_CURSOR_INVALID", "Cursor is ahead of the durable journal.")
            candidates = (await session.execute("""SELECT event_sequence,OCTET_LENGTH(payload) AS bytes FROM broker_option_event_outbox
                WHERE account_key=:key AND event_sequence>:after AND event_sequence<=:head ORDER BY event_sequence LIMIT :limit""",
                {"key": key, "after": query.after_sequence, "head": head, "limit": query.limit})).mappings().all()
            end, size = query.after_sequence, 0
            for candidate in candidates:
                if size and size + candidate["bytes"] > 16 * 1024 * 1024:
                    break
                end, size = candidate["event_sequence"], size + candidate["bytes"]
            records = (await session.execute("""SELECT payload FROM broker_option_event_outbox WHERE account_key=:key
                AND event_sequence>:after AND event_sequence<=:end ORDER BY event_sequence""",
                {"key": key, "after": query.after_sequence, "end": end})).mappings().all()
            return JournalPage(context=query.context, after_sequence=query.after_sequence, head_sequence=head,
                next_sequence=end, has_more=end < head, events=[_payload(record["payload"]) for record in records])
