"""Promote qualified option FILL items from the retained native page archive."""

from hashlib import sha256
from uuid import uuid4

from algo_trader_broker_sdk import BrokerContractError, BrokerConnectionError, dataclass_to_payload
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_events import OptionRawEvent, OptionNativeOrderQuery, OptionNativeInterpretation, OptionNonOptionActivity
from ati_shared_sdk.common.broker.options_events import native_event_facts
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.activity_backfill import ActivityInterpretRequest, ActivityInterpretProgress
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from pydantic import ValidationError

from .options_backfill import RunnerOptionActivityBackfill
from .options_journal import _payload, _row
from .options_normalization import RunnerOptionNormalizer, scope_of
from .options_recovery import recovery_policy


class RunnerOptionActivityInterpreter:
    def __init__(self, journal):
        self.journal, self.sessions = journal, journal.sessions
        self.archive, self.normalizer = RunnerOptionActivityBackfill(journal), RunnerOptionNormalizer(journal)

    async def _load(self, session, target, work_id, policy):
        work = await _row(session, "SELECT * FROM broker_option_activity_work WHERE account_key=:key AND work_id=:id",
            {"key": account_key(target), "id": work_id})
        require(work is not None, "ACTIVITY_EVIDENCE_CONFLICT", "Activity work item changed account.")
        item = await _row(session, "SELECT * FROM broker_option_activity_item WHERE page_id=:id AND ordinal=:ordinal",
            {"id": work["page_id"], "ordinal": work["ordinal"]})
        page = await _row(session, "SELECT * FROM broker_option_activity_page WHERE page_id=:id", {"id": work["page_id"]})
        require(item is not None and page is not None and page["state"] == "INDEXED" and
            page["account_key"] == item["account_key"] == account_key(target), "ACTIVITY_EVIDENCE_CONFLICT", "Activity page or index is missing.")
        scan = await self.archive._scan(session, page["scan_key"])
        require(_payload(scan['query_payload'])['source'] == policy.activity_source,
                "ACTIVITY_EVIDENCE_CONFLICT", "Retained activity source differs from the adapter declaration.")
        self.archive._retained(page, scan)
        index = _payload(page["index_payload"])
        require(digest(index) == page["index_hash"] and work["ordinal"] < len(index["items"]),
                "ACTIVITY_EVIDENCE_CONFLICT", "Retained native index changed.")
        proof = index["items"][work["ordinal"]]
        require((item["activity_id"], item["activity_type"], item["byte_start"], item["byte_end"]) ==
                (proof["activity_id"], proof["activity_type"], proof["start"], proof["end"]) and item["activity_type"] == policy.execution_activity_type,
                "ACTIVITY_EVIDENCE_CONFLICT", "Indexed activity is not the retained FILL item.")
        raw = page["raw_payload"][item["byte_start"]:item["byte_end"]]
        require(sha256(raw).hexdigest() == item["raw_hash"], "RAW_AUTHORITY_CONFLICT", "Original activity bytes changed.")
        observed = ExecutionTarget.model_validate(_payload(page["observed_target"]))
        return work, observed, OptionRawEvent(scope_of(observed), policy.execution_source, raw, item["activity_id"])

    def _order_event(self, record, target, order_id, policy):
        observed = ExecutionTarget.model_validate(_payload(record["observed_target"]))
        require(account_key(observed) == account_key(target) == record["account_key"] and record["requested_order_id"] == order_id,
                "NATIVE_ORDER_CONFLICT", "Native order evidence changed account or request.")
        require(sha256(record["raw_payload"]).hexdigest() == record["raw_hash"] and record["evidence_hash"] ==
                digest([record["account_key"], order_id, observed.model_dump(mode="json"), record["raw_hash"]]),
                "NATIVE_ORDER_CONFLICT", "Native order evidence changed bytes or scope.")
        return OptionRawEvent(scope_of(observed), policy.order_source, record["raw_payload"], order_id)

    async def _order(self, runtime, adapter, current, order_id):
        scope = scope_of(current)
        policy = recovery_policy(adapter, current)
        checked, _ = await runtime.guard(scope)
        require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed before native order lookup.")
        async with self.sessions() as session:
            cached = await _row(session, """SELECT * FROM broker_option_native_order_evidence
                WHERE account_key=:key AND requested_order_id=:id AND validated=TRUE ORDER BY created_at DESC,evidence_id LIMIT 1""",
                {"key": account_key(current), "id": order_id})
        if cached:
            return cached, self._order_event(cached, current, order_id, policy)
        query = OptionNativeOrderQuery(**dataclass_to_payload(scope), order_id=order_id)
        event = await adapter.read_option_order_evidence(query)
        require(type(event) is OptionRawEvent and event.scope == scope and event.source == policy.order_source and event.native_event_id == order_id,
                "BROKER_EVIDENCE_SCOPE_MISMATCH", "Native order response changed its captured query.")
        async with self.sessions() as session:
            await self.journal._lock(session, current)
            identity, raw_hash = "no_" + uuid4().hex, sha256(event.raw_payload).hexdigest()
            await session.execute("""INSERT INTO broker_option_native_order_evidence
                (evidence_id,account_key,requested_order_id,observed_target,raw_payload,raw_hash,evidence_hash)
                VALUES (:id,:key,:order,:target,:raw,:hash,:proof)""", {"id": identity, "key": account_key(current), "order": order_id,
                "target": canonical_bytes(current.model_dump(mode="json")).decode(), "raw": event.raw_payload, "hash": raw_hash,
                "proof": digest([account_key(current), order_id, current.model_dump(mode="json"), raw_hash])})
            cached = await _row(session, "SELECT * FROM broker_option_native_order_evidence WHERE evidence_id=:id", {"id": identity})
        checked, _ = await runtime.guard(scope)
        require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed while reading native order.")
        return cached, self._order_event(cached, current, order_id, policy)

    async def _process(self, runtime, adapter, target, work_id):
        try:
            policy = recovery_policy(adapter, target)
            async with self.sessions() as session:
                work, observed, event = await self._load(session, target, work_id, policy)
            if work["processing_state"] != "PENDING": return
            qualifications, orders = {}, {}
            async def qualify(native_id, symbol):
                value = await self.normalizer._resolve(observed, adapter.adapter_id, native_id, symbol)
                qualifications[(native_id, symbol)] = value
                return value
            async def native_order(order_id):
                record, proof = await self._order(runtime, adapter, target, order_id)
                orders[order_id] = record
                return proof
            value = await adapter.decode_option_event(event, qualify, native_order)
            require(type(value) in (OptionNativeInterpretation, OptionNonOptionActivity) and value.scope == event.scope,
                    "BROKER_OPTIONS_RESPONSE_INVALID", "Activity interpretation changed scope or shape.")
            value = option_from_payload(type(value), dataclass_to_payload(value))
            require(bool(orders), "NATIVE_ORDER_CONFLICT", "Activity requires independently retained order evidence.")
            checked, _ = await runtime.guard(scope_of(target))
            require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed before activity promotion.")
            async with self.sessions() as session:
                account = await self.journal._lock(session, target)
                fresh, retained_target, retained_event = await self._load(session, target, work_id, policy)
                require(retained_target == observed and retained_event == event, "RAW_AUTHORITY_CONFLICT", "Activity changed during interpretation.")
                if fresh["processing_state"] != "PENDING": return
                await self.normalizer.recheck_qualifications(session, observed, adapter.adapter_id, qualifications)
                for order_id, used in orders.items():
                    stored = await _row(session, "SELECT * FROM broker_option_native_order_evidence WHERE evidence_id=:id", {"id": used["evidence_id"]})
                    require(stored is not None and stored["evidence_hash"] == used["evidence_hash"], "NATIVE_ORDER_CONFLICT", "Used order proof changed.")
                    self._order_event(stored, target, order_id, policy)
                    await session.execute("UPDATE broker_option_native_order_evidence SET validated=TRUE WHERE evidence_id=:id", {"id": used["evidence_id"]})
                receipt_id = None
                if type(value) is OptionNativeInterpretation:
                    from .options_identity import check_native_origins
                    check_native_origins(adapter, observed, value, event.source)
                    facts = native_event_facts(value)
                    received = await self.journal.receive_in_transaction(session, observed, account, source=event.source,
                        raw_payload=event.raw_payload, native_event_id=event.native_event_id)
                    receipt_id = received.raw.receipt_id
                    await self.journal.normalize_in_transaction(session, observed, account, receipt_id, facts)
                await session.execute("""UPDATE broker_option_activity_work SET processing_state=:state,reason=:reason,receipt_id=:receipt
                    WHERE work_id=:id""", {"id": work_id, "state": "PUBLISHED" if receipt_id else "NON_OPTION",
                    "reason": "QUALIFIED_FILL_PUBLISHED" if receipt_id else "EXPLICIT_US_EQUITY_ORDER", "receipt": receipt_id})
        except (BrokerContractError, BrokerConnectionError, OptionDomainError, ValidationError) as exc:
            if isinstance(exc, OptionDomainError) and exc.code == "EXECUTION_TARGET_CHANGED": raise
            reason = getattr(exc, "code", "NATIVE_ACTIVITY_INVALID")
            async with self.sessions() as session:
                await self.journal._lock(session, target)
                await session.execute("UPDATE broker_option_activity_work SET reason=:reason WHERE work_id=:id AND account_key=:key AND processing_state='PENDING'",
                    {"id": work_id, "key": account_key(target), "reason": reason})

    async def replay(self, request, runtime, *, through=None, reset=False):
        request = ActivityInterpretRequest.model_validate(request.model_dump(mode="json"))
        target, scope = request.context, scope_of(request.context)
        adapter, _ = await runtime.guard(scope)
        require(recovery_policy(adapter, target).mode == 'ACTIVITY_PAGES',
                "ACTIVITY_SOURCE_UNSUPPORTED", "Adapter does not declare activity-page interpretation.")
        key = account_key(target)
        async with self.sessions() as session:
            await self.journal._lock(session, target)
            await session.execute("INSERT IGNORE INTO broker_option_activity_replay_cursor (account_key) VALUES (:key)", {"key": key})
            if reset:
                await session.execute('UPDATE broker_option_activity_replay_cursor SET after_work_id=0 WHERE account_key=:key', {'key':key})
            cursor = await _row(session, "SELECT after_work_id FROM broker_option_activity_replay_cursor WHERE account_key=:key", {"key": key})
            records = (await session.execute("""SELECT work_id FROM broker_option_activity_work WHERE account_key=:key
                AND processing_state='PENDING' AND work_id>:after AND (:through IS NULL OR work_id<=:through) ORDER BY work_id LIMIT :limit""",
                {"key": key, "after": cursor["after_work_id"], "limit": request.limit, 'through':through})).mappings().all()
            if not records:
                await session.execute("UPDATE broker_option_activity_replay_cursor SET after_work_id=0 WHERE account_key=:key", {"key": key})
        for record in records:
            checked, _ = await runtime.guard(scope)
            require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed during activity replay.")
            await self._process(runtime, adapter, target, record["work_id"])
            async with self.sessions() as session:
                await self.journal._lock(session, target)
                await session.execute("UPDATE broker_option_activity_replay_cursor SET after_work_id=:after WHERE account_key=:key", {"key": key, "after": record["work_id"]})
        async with self.sessions() as session:
            counts = (await session.execute("SELECT processing_state,COUNT(*) AS n FROM broker_option_activity_work WHERE account_key=:key GROUP BY processing_state", {"key": key})).mappings().all()
        counts = {value["processing_state"]: value["n"] for value in counts}
        checked, _ = await runtime.guard(scope)
        require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed while returning activity progress.")
        return ActivityInterpretProgress(context=target, attempted=len(records), published=counts.get("PUBLISHED", 0),
            non_option=counts.get("NON_OPTION", 0), pending=counts.get("PENDING", 0), source_complete=False)
