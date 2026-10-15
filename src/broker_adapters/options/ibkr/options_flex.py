"""Durable Flex statements, economic revisions and completed report days."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionActivityPage, OptionLifecycleEvent, option_from_payload
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.flex import FlexCoverage, FlexStatementReceipt
from ati_shared_sdk.common.options.models import ExecutionTarget


def generated_time(value):
    for fmt in ("%Y%m%d;%H%M%S", "%Y-%m-%d;%H:%M:%S", "%Y-%m-%d;%H%M%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    require(False, "FLEX_GENERATION_TIME_INVALID", "Use a supported unambiguous Flex generation date/time format.")


def event_economics(item):
    return {key: value for key, value in dataclass_to_payload(item).items()
        if key not in {"revision", "correction_of_revision", "observed_at", "raw_ref"}}


async def row(session, sql, params):
    return (await session.execute(sql, params)).mappings().first()


class FlexStatements:
    def __init__(self, sessions, scope):
        self.sessions, self.scope = sessions, scope

    async def coverage(self, query):
        require(query.context == ExecutionTarget(broker="IBKR", environment=self.scope.environment.upper(),
            account_id=self.scope.account, profile_id=self.scope.profile_id, expected_generation=self.scope.expected_generation),
            "EXECUTION_TARGET_CHANGED", "Coverage belongs to another verified account.")
        params = dict(key=self.scope.execution_target, first=date.fromisoformat(query.from_date), last=date.fromisoformat(query.to_date))
        async with self.sessions() as session:
            # Serialize with statement/day publication, without creating or
            # advancing coverage merely because someone reads this report.
            await row(session, "SELECT account_key FROM broker_option_flex_account WHERE account_key=:key FOR UPDATE", params)
            days = (await session.execute("""SELECT d.trade_date,d.file_hash,d.generated_local,
                s.from_date,s.to_date,s.generated_local AS statement_generated,s.complete,s.page_payload,s.page_hash
                FROM broker_option_flex_day d JOIN broker_option_flex_statement s
                  ON s.account_key=d.account_key AND s.file_hash=d.file_hash
                WHERE d.account_key=:key AND d.trade_date BETWEEN :first AND :last ORDER BY d.trade_date""", params)).mappings().all()
            statements = (await session.execute("""SELECT file_hash,from_date,to_date,generated_local,complete,page_payload,page_hash
                FROM broker_option_flex_statement WHERE account_key=:key AND from_date<=:last AND to_date>=:first
                ORDER BY file_hash LIMIT 10001""", params)).mappings().all()
            pending = (await session.execute("""SELECT CONCAT('FLEX_TRADE_CANCEL_PENDING:',cancellation_id) AS ref
                FROM broker_option_flex_trade_cancel WHERE account_key=:key AND published_revision IS NULL
                UNION ALL SELECT CONCAT('FLEX_FEE_PENDING:',observation_id) AS ref
                FROM broker_option_flex_fee WHERE account_key=:key AND published_revision IS NULL LIMIT 20001""", params)).mappings().all()
            observed = utc_string(datetime.now(timezone.utc))
        require(len(statements) <= 10000 and len(pending) <= 20000, "FLEX_COVERAGE_LIMIT", "Narrow the report range or resolve pending financial work.")
        covered, by_date = [], {}
        for saved in days:
            payload = strict_json_loads(saved["page_payload"])
            require(saved["complete"] and payload["complete"] and digest(payload) == saved["page_hash"] and
                saved["from_date"] <= saved["trade_date"] <= saved["to_date"] and saved["statement_generated"] == saved["generated_local"],
                "FLEX_STATEMENT_CONFLICT", "Published coverage must match its complete retained statement.")
            day = saved["trade_date"].isoformat()
            by_date[day] = saved["generated_local"]
            covered.append(dict(report_date=day, file_hash=saved["file_hash"],
                generated_at_local=saved["generated_local"].isoformat(timespec="seconds")))
        unresolved = {saved["ref"] for saved in pending}
        for saved in statements:
            payload = strict_json_loads(saved["page_payload"])
            require(digest(payload) == saved["page_hash"] and bool(saved["complete"]) == payload["complete"],
                "FLEX_STATEMENT_CONFLICT", "Stored statement changed.")
            if saved["complete"]:
                continue
            first, last = max(params["first"], saved["from_date"]), min(params["last"], saved["to_date"])
            # An older incomplete report does not undo a newer completed one.
            if any(by_date.get((first + timedelta(days=i)).isoformat(), datetime.min) <= saved["generated_local"]
                    for i in range((last - first).days + 1)):
                unresolved.add("FLEX_STATEMENT_PENDING:" + saved["file_hash"])
        require(len(unresolved) <= 20000, "FLEX_COVERAGE_LIMIT", "Resolve pending statements before reading this range.")
        missing = [(params["first"] + timedelta(days=i)).isoformat() for i in range((params["last"] - params["first"]).days + 1)
            if (params["first"] + timedelta(days=i)).isoformat() not in by_date]
        body = dict(query.model_dump(mode="json"), basis="RETAINED_FLEX_REPORT_DAYS", days=covered,
            missing_dates=missing, unresolved_refs=sorted(unresolved), complete=not missing and not unresolved)
        return FlexCoverage(**body, observed_at=observed, coverage_hash=digest(body))

    async def source_statement(self):
        async with self.sessions() as session:
            saved = await row(session, """SELECT s.file_hash,e.raw_payload
                FROM broker_option_flex_statement s JOIN broker_option_lifecycle_evidence e
                  ON e.account_key=s.account_key AND e.raw_hash=s.file_hash
                WHERE s.account_key=:key
                ORDER BY s.generated_local DESC,s.received_at DESC,s.file_hash DESC LIMIT 1""",
                {"key": self.scope.execution_target})
        if saved is None:
            return None
        raw = bytes(saved["raw_payload"])
        require(sha256(raw).hexdigest() == saved["file_hash"], "FLEX_FILE_INVALID", "Stored Flex statement changed.")
        return raw

    async def trade_cancellations(self, raw, proofs):
        from .options_flex_trades import FlexTradeCancellations
        return await FlexTradeCancellations(self.sessions).retain(self.scope, raw, proofs)

    async def cancellation_pending(self):
        from .options_flex_trades import FlexTradeCancellations
        return await FlexTradeCancellations(self.sessions).pending(self.scope)

    async def trade_fees(self, raw, metadata, proofs):
        from .options_flex_fees import FlexTradeFees
        return await FlexTradeFees(self.sessions).retain(self.scope, raw, metadata, proofs)

    async def fee_pending(self):
        from .options_flex_fees import FlexTradeFees
        return await FlexTradeFees(self.sessions).pending(self.scope)

    async def _advance_days(self, session, saved):
        """Only published financial work can complete parsed report coverage."""
        page = strict_json_loads(saved["page_payload"])
        require(digest(page) == saved["page_hash"] and bool(saved["complete"]) == page["complete"],
                "FLEX_STATEMENT_CONFLICT", "Stored statement changed.")
        if not saved["complete"]:
            return
        params = {"key": self.scope.execution_target, "file": saved["file_hash"]}
        pending = await row(session, """SELECT receipt_id FROM broker_option_flex_trade_cancel
            WHERE account_key=:key AND published_revision IS NULL
            UNION ALL SELECT receipt_id FROM broker_option_flex_fee
            WHERE account_key=:key AND published_revision IS NULL LIMIT 1""", params)
        if pending is not None:
            return
        original = await row(session, """SELECT raw_payload FROM broker_option_lifecycle_evidence
            WHERE account_key=:key AND raw_hash=:file""", params)
        require(original is not None and sha256(bytes(original["raw_payload"])).hexdigest() == saved["file_hash"],
                "FLEX_FILE_INVALID", "Completed report needs its retained original bytes.")
        start, end = saved["from_date"], saved["to_date"]
        require(0 <= (end - start).days <= 365, "FLEX_STATEMENT_CONFLICT", "Stored coverage changed.")
        for offset in range((end - start).days + 1):
            await session.execute("""INSERT INTO broker_option_flex_day
                (account_key,trade_date,file_hash,generated_local) VALUES (:key,:day,:file,:generated)
                ON DUPLICATE KEY UPDATE
                  file_hash=IF(VALUES(generated_local)>generated_local,VALUES(file_hash),file_hash),
                  generated_local=GREATEST(generated_local,VALUES(generated_local))""",
                {**params, "day": start + timedelta(days=offset), "generated": saved["generated_local"]})

    async def record(self, raw, metadata, page):
        require(type(page) is OptionActivityPage and page.next_cursor is None, "FLEX_STATEMENT_INVALID", "Persist a whole parsed statement.")
        key, file_hash = self.scope.execution_target, sha256(raw).hexdigest()
        start = date.fromisoformat(metadata["_from_date"])
        end = date.fromisoformat(metadata["_to_date"])
        generated = generated_time(metadata["whenGenerated"])
        query = metadata["_query_name"]
        require(0 <= (end - start).days <= 365 and type(query) is str and 0 < len(query) <= 255,
                "FLEX_STATEMENT_INVALID", "Flex statement coverage or query name is invalid.")
        params = {"key": key, "file": file_hash}
        async with self.sessions() as session:
            await session.execute("""INSERT IGNORE INTO broker_option_flex_account (account_key) VALUES (:key)""", params)
            await row(session, "SELECT account_key FROM broker_option_flex_account WHERE account_key=:key FOR UPDATE", params)
            original = await row(session, "SELECT raw_payload FROM broker_option_lifecycle_evidence WHERE account_key=:key AND raw_hash=:file", params)
            require(original is not None and bytes(original["raw_payload"]) == raw, "FLEX_FILE_INVALID", "Statement must be retained before projection.")
            previous = await row(session, "SELECT * FROM broker_option_flex_statement WHERE account_key=:key AND file_hash=:file", params)
            if previous:
                payload = strict_json_loads(previous["page_payload"])
                require(digest(payload) == previous["page_hash"], "FLEX_STATEMENT_CONFLICT", "Stored statement changed.")
                if payload["complete"]:
                    await self._advance_days(session, previous)
                    return option_from_payload(OptionActivityPage, payload)
            events, unresolved = [], list(page.unresolved_refs)
            for item in page.events:
                identity, economics = digest([item.source, item.event_id]), digest(event_economics(item))
                event_params = {**params, "event": identity}
                prior = await row(session, """SELECT * FROM broker_option_flex_revision
                    WHERE account_key=:key AND activity_key=:event ORDER BY revision DESC LIMIT 1""", event_params)
                if prior:
                    wire = strict_json_loads(prior["payload"])
                    require(digest(wire) == prior["payload_hash"], "FLEX_REVISION_CONFLICT", "Stored Flex event changed.")
                    old = option_from_payload(OptionLifecycleEvent, wire)
                    financial = {"signed_option_contracts_delta", "delivered_shares", "cash_delta"}
                    before, after = event_economics(old), event_economics(item)
                    require({k: v for k, v in before.items() if k not in financial} ==
                            {k: v for k, v in after.items() if k not in financial},
                            "FLEX_REVISION_CONFLICT", "Flex revision changed lifecycle identity.")
                    latest_seen = prior["latest_seen_local"] or prior["generated_local"]
                    if economics == prior["economics_hash"]:
                        await session.execute("""UPDATE broker_option_flex_revision SET latest_seen_local=:generated
                            WHERE account_key=:key AND activity_key=:event AND revision=:revision
                            AND COALESCE(latest_seen_local,generated_local)<:generated""",
                            {**event_params, "revision": old.revision, "generated": generated})
                        events.append(old)
                        continue
                    if generated < latest_seen:
                        # An older imported report cannot undo a newer correction.
                        events.append(old)
                        continue
                    if generated == latest_seen:
                        unresolved.append("FLEX_REVISION_CONFLICT:" + identity)
                        continue
                    if old.signed_option_contracts_delta == 0 and item.signed_option_contracts_delta != 0:
                        unresolved.append("FLEX_REVERSAL_REINSTATEMENT_REQUIRES_REVIEW:" + identity)
                        events.append(old)
                        continue
                    if item.signed_option_contracts_delta == 0:
                        source = await row(session, """SELECT raw_payload FROM broker_option_lifecycle_evidence
                            WHERE account_key=:key AND raw_hash=:proof""", {**params, "proof": item.raw_ref})
                        require(source is not None and sha256(bytes(source["raw_payload"])).hexdigest() == item.raw_ref,
                                "FLEX_REVERSAL_SOURCE_INVALID", "Reversal must retain its native row proof.")
                        proof = strict_json_loads(bytes(source["raw_payload"]))
                        require(proof.get("source") == "IB_FLEX_EAE_REVERSAL" and proof.get("file_ref") == file_hash
                                and proof.get("original_economics") == before,
                                "FLEX_REVERSAL_SOURCE_INVALID", "Reversal must identify the latest lifecycle economics.")
                    item = replace(item, revision=old.revision + 1, correction_of_revision=old.revision)
                elif item.signed_option_contracts_delta == 0:
                    unresolved.append("FLEX_REVERSAL_ORIGINAL_MISSING:" + identity)
                    continue
                payload = dataclass_to_payload(item)
                await session.execute("""INSERT INTO broker_option_flex_revision
                    (account_key,activity_key,revision,file_hash,generated_local,latest_seen_local,effective_date,economics_hash,payload_hash,payload)
                    VALUES (:key,:event,:revision,:file,:generated,:generated,:day,:economics,:hash,:payload)""",
                    {**event_params, "revision": item.revision, "generated": generated, "day": item.effective_date,
                     "economics": economics, "hash": digest(payload), "payload": canonical_bytes(payload).decode()})
                events.append(item)
            if page.complete:
                existing = (await session.execute("""SELECT r.activity_key FROM broker_option_flex_revision r
                    JOIN broker_option_flex_statement s ON s.account_key=r.account_key AND s.file_hash=r.file_hash
                    WHERE r.account_key=:key AND r.effective_date BETWEEN :start AND :end
                    AND s.query_name=:query AND r.generated_local<:generated
                    AND NOT EXISTS (SELECT 1 FROM broker_option_flex_revision n WHERE
                        n.account_key=r.account_key AND n.activity_key=r.activity_key AND n.revision>r.revision)""",
                    {**params, "start": start, "end": end, "query": query, "generated": generated})).mappings().all()
                present = {digest([item.source, item.event_id]) for item in page.events}
                # Absence alone is not an explicit broker bust/reversal. Keep
                # the prior economic event and expose the removal for review.
                unresolved.extend("FLEX_REMOVAL_REQUIRES_REVIEW:" + value["activity_key"] for value in existing
                    if value["activity_key"] not in present)
            result = OptionActivityPage(tuple(events), None, not unresolved, page.observed_at, tuple(sorted(set(unresolved))))
            wire = dataclass_to_payload(result)
            await session.execute("""INSERT INTO broker_option_flex_statement
                (account_key,file_hash,query_name,from_date,to_date,generated_local,complete,page_hash,page_payload)
                VALUES (:key,:file,:query,:start,:end,:generated,:complete,:hash,:payload)
                ON DUPLICATE KEY UPDATE complete=VALUES(complete),page_hash=VALUES(page_hash),page_payload=VALUES(page_payload)""",
                {**params, "query": query, "start": start, "end": end, "generated": generated,
                 "complete": result.complete, "hash": digest(wire), "payload": canonical_bytes(wire).decode()})
            saved = await row(session, "SELECT * FROM broker_option_flex_statement WHERE account_key=:key AND file_hash=:file", params)
            await self._advance_days(session, saved)
            return result

    async def receipt(self, file_hash):
        async with self.sessions() as session:
            await row(session, "SELECT account_key FROM broker_option_flex_account WHERE account_key=:key FOR UPDATE",
                {"key": self.scope.execution_target})
            saved = await row(session, "SELECT * FROM broker_option_flex_statement WHERE account_key=:key AND file_hash=:file",
                {"key": self.scope.execution_target, "file": file_hash})
            require(saved is not None, "FLEX_STATEMENT_NOT_FOUND", "No parsed statement exists for this account and file.")
            await self._advance_days(session, saved)
        require(saved is not None, "FLEX_STATEMENT_NOT_FOUND", "No parsed statement exists for this account and file.")
        page = strict_json_loads(saved["page_payload"])
        require(digest(page) == saved["page_hash"], "FLEX_STATEMENT_CONFLICT", "Stored statement changed.")
        pending = await self.cancellation_pending() + await self.fee_pending()
        target = ExecutionTarget(broker="IBKR", environment=self.scope.environment.upper(), account_id=self.scope.account,
            profile_id=self.scope.profile_id, expected_generation=self.scope.expected_generation)
        return FlexStatementReceipt(context=target, file_hash=file_hash, from_date=saved["from_date"].isoformat(),
            to_date=saved["to_date"].isoformat(), generated_at_local=saved["generated_local"].isoformat(timespec="seconds"),
            complete=bool(saved["complete"]) and not pending, event_count=len(page["events"]),
            unresolved_refs=sorted(set(page["unresolved_refs"] + list(pending))))

    async def page(self, cursor, limit):
        async with self.sessions() as session:
            params = {"key": self.scope.execution_target}
            await row(session, "SELECT account_key FROM broker_option_flex_account WHERE account_key=:key FOR UPDATE", params)
            latest = await row(session, """SELECT * FROM broker_option_flex_statement
                WHERE account_key=:key ORDER BY generated_local DESC,received_at DESC,file_hash DESC LIMIT 1""", params)
            if latest is None:
                return None
            await self._advance_days(session, latest)
            rows = (await session.execute("""SELECT r.payload,r.payload_hash FROM broker_option_flex_revision r
                WHERE r.account_key=:key AND NOT EXISTS (SELECT 1 FROM broker_option_flex_revision n
                    WHERE n.account_key=r.account_key AND n.activity_key=r.activity_key AND n.revision>r.revision)
                ORDER BY r.activity_key LIMIT 10001""", params)).mappings().all()
        require(len(rows) <= 10000, "FLEX_EVENT_LIMIT", "Lifecycle projection exceeds the supported account event bound.")
        revision = digest([latest["page_hash"], [value["payload_hash"] for value in rows]])
        offset = 0
        if cursor:
            head, _, tail = cursor.partition(":")
            require(head == revision and tail.isascii() and tail.isdecimal(), "FLEX_CURSOR_STALE", "Restart the lifecycle query after a report update.")
            offset = int(tail)
        require(offset <= len(rows), "FLEX_CURSOR_STALE", "Lifecycle cursor is outside the current projection.")
        events = []
        for value in rows[offset:offset + limit]:
            payload = strict_json_loads(value["payload"])
            require(digest(payload) == value["payload_hash"], "FLEX_REVISION_CONFLICT", "Stored Flex event changed.")
            events.append(option_from_payload(OptionLifecycleEvent, payload))
        latest_page = strict_json_loads(latest["page_payload"])
        require(digest(latest_page) == latest["page_hash"], "FLEX_STATEMENT_CONFLICT", "Stored statement changed.")
        next_cursor = revision + ":" + str(offset + limit) if offset + limit < len(rows) else None
        pending = await self.cancellation_pending() + await self.fee_pending()
        return OptionActivityPage(tuple(events), next_cursor, latest_page["complete"] and next_cursor is None and not pending,
            latest_page["observed_at"], tuple(sorted(set(latest_page["unresolved_refs"] + list(pending)))))
