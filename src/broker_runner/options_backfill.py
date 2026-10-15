"""Crash-recoverable acquisition of original broker activity pages.

Pages are source evidence, not order facts. Each page is committed before its
adapter indexes it. Indexes, server-owned cursor and incomplete source marks
then commit together. Neither the last page nor an empty result certifies
fills, fees, lifecycle or account reconciliation.
"""

from datetime import timezone
from hashlib import sha256
from uuid import uuid4

from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_backfill import OptionActivityScanPage, OptionRawActivityPage, OptionActivityPageIndex
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.activity_backfill import ActivityBackfillProgress, ActivityBackfillRequest
from ati_shared_sdk.common.options.broker_journal import SourceWatermark
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget

from .options_journal import _payload, _row
from .options_normalization import scope_of
from .options_recovery import recovery_policy


def capture_hash(scan, number, cursor, target, request, raw_hash):
    return digest([scan, number, cursor, target, request, raw_hash])


class RunnerOptionActivityBackfill:
    def __init__(self, journal):
        self.journal, self.sessions = journal, journal.sessions

    async def _scan(self, session, key):
        scan = await _row(session, "SELECT * FROM broker_option_activity_scan WHERE scan_key=:key", {"key": key})
        require(scan is not None and digest(_payload(scan["query_payload"])) == scan["query_hash"],
                "ACTIVITY_SCAN_CONFLICT", "Retained activity query changed.")
        require(key == digest([scan["account_key"], scan["scan_id"]]), "ACTIVITY_SCAN_CONFLICT", "Retained scan identity changed.")
        return scan

    async def _marks(self, session, target, account, scan, ref, reason):
        query = _payload(scan["query_payload"])
        clock = await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
        for dataset in ("EXECUTIONS", "FEES", "LIFECYCLE"):
            await self.journal.watermark_in_transaction(session, target, account, SourceWatermark(
                source=query['source'], dataset=dataset, source_ref=ref, query_hash=scan["query_hash"],
                range_start=query["range_start"], range_end=query["range_end"], cursor=scan["page_cursor"],
                source_complete=False, unresolved_refs=list(dict.fromkeys([reason, "ACTIVITY_NORMALIZATION_PENDING"])),
                reconciled_at=utc_string(clock["now"].replace(tzinfo=timezone.utc))))

    async def _prepare(self, request, adapter):
        target = request.context
        policy = recovery_policy(adapter, target)
        require(policy.mode == 'ACTIVITY_PAGES', "ACTIVITY_SOURCE_UNSUPPORTED", "Adapter does not declare activity-page recovery.")
        query = dict(source=policy.activity_source, adapter_id=adapter.adapter_id, range_start=request.range_start,
                     range_end=request.range_end, direction="asc", page_size=100, range_basis="CREATED_AT")
        key = digest([account_key(target), request.scan_id])
        async with self.sessions() as session:
            account = await self.journal._lock(session, target)
            clock = await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
            require(utc_datetime(request.range_end).replace(tzinfo=None) <= clock["now"],
                    "SOURCE_RANGE_INVALID", "Activity range cannot end in the future.")
            existing = await _row(session, "SELECT scan_key FROM broker_option_activity_scan WHERE scan_key=:key", {"key": key})
            if not existing:
                await session.execute("""INSERT INTO broker_option_activity_scan
                    (scan_key,account_key,scan_id,query_payload,query_hash,reason)
                    VALUES (:key,:account,:id,:query,:hash,'ACTIVITY_PAGE_PENDING')""",
                    {"key": key, "account": account_key(target), "id": request.scan_id,
                     "query": canonical_bytes(query).decode(), "hash": digest(query)})
                await self._marks(session, target, account, await self._scan(session, key), "scan_" + key, "ACTIVITY_PAGE_PENDING")
            scan = await self._scan(session, key)
            require(scan["account_key"] == account_key(target) and scan["scan_id"] == request.scan_id and scan["query_hash"] == digest(query),
                    "ACTIVITY_SCAN_CONFLICT", "One activity scan cannot change its account or query.")
        return key

    async def _next(self, target, key):
        async with self.sessions() as session:
            await self.journal._lock(session, target)
            scan = await self._scan(session, key)
            require(scan["account_key"] == account_key(target), "EXECUTION_TARGET_CHANGED", "Scan changed account.")
            pending = await _row(session, """SELECT * FROM broker_option_activity_page
                WHERE scan_key=:key AND page_number=:number AND state='RAW' AND cursor_in <=> :cursor
                ORDER BY received_at,page_id LIMIT 1""", {"key": key, "number": scan["pages_indexed"] + 1, "cursor": scan["page_cursor"]})
            return scan, pending

    async def _capture(self, target, scan, page):
        require(type(page) is OptionRawActivityPage, "BROKER_OPTIONS_RESPONSE_INVALID", "Adapter must return original activity bytes.")
        async with self.sessions() as session:
            await self.journal._lock(session, target)
            identity = "ap_" + uuid4().hex
            await session.execute("""INSERT INTO broker_option_activity_page
                (page_id,scan_key,account_key,page_number,cursor_in,observed_target,request_payload,raw_payload,raw_hash,capture_hash)
                VALUES (:id,:scan,:account,:number,:cursor,:target,:request,:raw,:hash,:capture)""",
                {"id": identity, "scan": scan["scan_key"], "account": account_key(target), "number": scan["pages_indexed"] + 1,
                 "cursor": scan["page_cursor"], "target": canonical_bytes(target.model_dump(mode="json")).decode(),
                 "request": canonical_bytes(dataclass_to_payload(page.request)).decode(),
                 "raw": page.raw_payload, "hash": sha256(page.raw_payload).hexdigest(),
                 "capture": capture_hash(scan["scan_key"], scan["pages_indexed"] + 1, scan["page_cursor"],
                     target.model_dump(mode="json"), dataclass_to_payload(page.request), sha256(page.raw_payload).hexdigest())})
            return await _row(session, "SELECT * FROM broker_option_activity_page WHERE page_id=:id", {"id": identity})

    def _retained(self, record, scan):
        require(sha256(record["raw_payload"]).hexdigest() == record["raw_hash"], "RAW_AUTHORITY_CONFLICT", "Native activity bytes changed.")
        require(record["capture_hash"] == capture_hash(record["scan_key"], record["page_number"], record["cursor_in"],
            _payload(record["observed_target"]), _payload(record["request_payload"]), record["raw_hash"]),
            "ACTIVITY_SCAN_CONFLICT", "Native activity capture metadata changed.")
        target = ExecutionTarget.model_validate(_payload(record["observed_target"]))
        require(account_key(target) == scan["account_key"] == record["account_key"], "EXECUTION_TARGET_CHANGED", "Activity page changed stable account.")
        query = _payload(scan["query_payload"])
        expected = OptionActivityScanPage(**dataclass_to_payload(scope_of(target)), range_start=query["range_start"],
            range_end=query["range_end"], cursor=record["cursor_in"])
        require(_payload(record["request_payload"]) == dataclass_to_payload(expected), "ACTIVITY_SCAN_CONFLICT", "Native page query changed.")
        return OptionRawActivityPage(expected, query['source'], record["raw_payload"])

    async def _index(self, target, key, record, adapter):
        # Parsing is intentionally outside the account lock, after raw commit.
        async with self.sessions() as session:
            scan = await self._scan(session, key)
        page = self._retained(record, scan)
        reason, index = None, None
        try:
            value = adapter.index_option_activity_page(page)
            require(type(value) is OptionActivityPageIndex, "BROKER_OPTIONS_RESPONSE_INVALID", "Invalid native activity index.")
            index = option_from_payload(OptionActivityPageIndex, dataclass_to_payload(value))
            require(all(item.end <= len(page.raw_payload) and item.activity_id != page.request.cursor for item in index.items),
                    "ACTIVITY_INDEX_INVALID", "Native activity spans or cursor differ from retained bytes.")
        except BrokerContractError:
            reason = "ACTIVITY_PAGE_INVALID"
        async with self.sessions() as session:
            account = await self.journal._lock(session, target)
            current = await self._scan(session, key)
            fresh = await _row(session, "SELECT * FROM broker_option_activity_page WHERE page_id=:id", {"id": record["page_id"]})
            require(fresh is not None and fresh["scan_key"] == key, "ACTIVITY_SCAN_CONFLICT", "Native activity receipt changed.")
            self._retained(fresh, current)
            require(fresh["capture_hash"] == record["capture_hash"], "RAW_AUTHORITY_CONFLICT", "Activity evidence changed while indexing.")
            if fresh["state"] != "RAW": return fresh["state"] == "INDEXED"
            if current["pages_indexed"] + 1 != record["page_number"] or current["page_cursor"] != record["cursor_in"] or current["pagination_exhausted"]:
                await session.execute("UPDATE broker_option_activity_page SET state='STALE',reason='CONCURRENT_PAGE_RETAINED' WHERE page_id=:id", {"id": record["page_id"]})
                return True
            if index is not None and index.next_cursor is not None:
                previous = await _row(session, "SELECT page_id FROM broker_option_activity_page WHERE scan_key=:key AND state='INDEXED' AND cursor_out=:cursor LIMIT 1",
                    {"key": key, "cursor": index.next_cursor})
                if previous: reason = "ACTIVITY_PAGINATION_CYCLE"
            if reason:
                await session.execute("UPDATE broker_option_activity_page SET state='INVALID',reason=:reason WHERE page_id=:id", {"id": record["page_id"], "reason": reason})
                await session.execute("UPDATE broker_option_activity_scan SET reason=:reason WHERE scan_key=:key", {"key": key, "reason": reason})
                await self._marks(session, target, account, current, record["page_id"], reason)
                return False
            wire = dataclass_to_payload(index)
            for ordinal, item in enumerate(index.items):
                policy = recovery_policy(adapter, target)
                raw_hash = sha256(page.raw_payload[item.start:item.end]).hexdigest()
                seen = None
                if item.activity_type in policy.financial_activity_types:
                    seen = await _row(session, """SELECT page_id FROM broker_option_activity_item
                        WHERE account_key=:key AND activity_id=:id AND activity_type=:type AND raw_hash=:hash LIMIT 1""",
                        dict(key=account_key(target), id=item.activity_id, type=item.activity_type, hash=raw_hash))
                await session.execute("""INSERT INTO broker_option_activity_item
                    (page_id,account_key,ordinal,activity_id,activity_type,byte_start,byte_end,raw_hash)
                    VALUES (:page,:key,:ordinal,:id,:type,:start,:end,:hash)""",
                    {"page": record["page_id"], "key": account_key(target), "ordinal": ordinal, "id": item.activity_id,
                     "type": item.activity_type, "start": item.start, "end": item.end,
                     "hash": raw_hash})
                if item.activity_type in policy.financial_activity_types and seen is None and self.journal.signals is not None:
                    session.after_commit(lambda: self.journal.signals.notify('runner.options.financial', account_key(target)))
                if item.activity_type == policy.execution_activity_type:
                    await session.execute("INSERT INTO broker_option_activity_work (page_id,ordinal,account_key) VALUES (:page,:ordinal,:key)",
                        {"page": record["page_id"], "ordinal": ordinal, "key": account_key(target)})
                    if self.journal.signals is not None:
                        session.after_commit(lambda: self.journal.signals.notify('runner.options.interpret', account_key(target)))
            await session.execute("""UPDATE broker_option_activity_page SET state='INDEXED',accepted_number=page_number,
                cursor_out=:cursor,index_payload=:payload,index_hash=:hash,reason='ACTIVITY_NORMALIZATION_PENDING' WHERE page_id=:id""",
                {"id": record["page_id"], "cursor": index.next_cursor, "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})
            reason = "ACTIVITY_NORMALIZATION_PENDING" if index.next_cursor is None else "ACTIVITY_PAGE_PENDING"
            await session.execute("""UPDATE broker_option_activity_scan SET pages_indexed=pages_indexed+1,
                records_indexed=records_indexed+:count,page_cursor=:cursor,pagination_exhausted=:exhausted,reason=:reason WHERE scan_key=:key""",
                {"key": key, "count": len(index.items), "cursor": index.next_cursor, "exhausted": index.next_cursor is None, "reason": reason})
            await self._marks(session, target, account, await self._scan(session, key), record["page_id"], reason)
        return True

    async def collect(self, request, runtime):
        request = ActivityBackfillRequest.model_validate(request.model_dump(mode="json"))
        target, scope = request.context, scope_of(request.context)
        adapter, _ = await runtime.guard(scope)
        key = await self._prepare(request, adapter)
        for _ in range(request.page_budget):
            checked, _ = await runtime.guard(scope)
            require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed during activity scan.")
            scan, record = await self._next(target, key)
            if scan["pagination_exhausted"]: break
            require(scan["pages_indexed"] < 10000, "ACTIVITY_SCAN_LIMIT", "Activity scan reached its page bound; use smaller overlapping windows.")
            if record is None:
                native_request = OptionActivityScanPage(**dataclass_to_payload(scope), range_start=request.range_start,
                    range_end=request.range_end, cursor=scan["page_cursor"])
                page = await adapter.read_option_activity_page(native_request)
                require(type(page) is OptionRawActivityPage and page.request == native_request and page.source == _payload(scan['query_payload'])['source'],
                        "BROKER_EVIDENCE_SCOPE_MISMATCH", "Activity response changed its captured query or source.")
                record = await self._capture(target, scan, page)
            checked, _ = await runtime.guard(scope)
            require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed while acquiring native activities.")
            if not await self._index(target, key, record, adapter): break
        scan, _ = await self._next(target, key)
        checked, _ = await runtime.guard(scope)
        require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed while returning activity progress.")
        return ActivityBackfillProgress(context=target, scan_id=request.scan_id, query_hash=scan["query_hash"],
            pages_indexed=scan["pages_indexed"], records_indexed=scan["records_indexed"],
            pagination_exhausted=bool(scan["pagination_exhausted"]), source_complete=False,
            unresolved_refs=list(dict.fromkeys([scan["reason"], "ACTIVITY_NORMALIZATION_PENDING"])))
