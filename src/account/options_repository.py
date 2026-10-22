"""Durable option account observations, lifecycle revisions and checkpoints.

Only trusted Account collection code calls record(). Broker observations and
Orders ownership arrive through separate ports, never from a browser request.
"""

from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from ati_shared_sdk.common.options.account_evidence import (
    AccountFeeEvidence,
    BrokerAccountObservation,
    LifecycleEvidence,
    OptionAccountCapabilities,
    OrdersOwnershipEvidence,
    account_key,
    account_readiness_reasons,
    reconcile_account,
)
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget


class OptionAccountRepository:
    def __init__(self, session_factory: Callable, *, clock: Callable[[], datetime] | None = None):
        self.sessions = session_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.signals = None

    @staticmethod
    async def _row(session, sql, params):
        result = await session.execute(sql, params)
        row = result.mappings().first()
        return dict(row) if row is not None else None

    @staticmethod
    def _payload(value):
        return strict_json_loads(value)

    @staticmethod
    def _scope(row, target):
        require(row is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Account has no option evidence.")
        require(row["profile_id"] == target.profile_id and row["generation"] == target.expected_generation,
                "EXECUTION_TARGET_CHANGED", "Account evidence belongs to another connection generation.")

    async def _event(self, session, key, checkpoint, payload):
        await session.execute("""INSERT INTO option_account_outbox
            (event_id,account_key,checkpoint,payload,created_at)
            VALUES (:id,:key,:checkpoint,:payload,UTC_TIMESTAMP(6))""",
            {"id": str(uuid4()), "key": key, "checkpoint": checkpoint, "payload": canonical_bytes(payload).decode()})
        if self.signals is not None:
            session.after_commit(lambda: self.signals.notify('options.account', key))

    async def record(self, observation: BrokerAccountObservation, ownership: OrdersOwnershipEvidence,
                     capabilities: OptionAccountCapabilities) -> dict:
        target = observation.execution_target
        require(target == ownership.execution_target == capabilities.execution_target,
                "EXECUTION_TARGET_CHANGED", "All account evidence must share one exact scope.")
        now = self.clock()
        require(now.tzinfo is not None, "TIME_INVALID", "Account clock must be timezone aware.")
        for value in (observation.received_at, ownership.as_of, capabilities.snapshot_at):
            require(utc_datetime(value) <= now, "TIME_INVALID", "Account evidence is in the future.")
        request_hash = digest({"observation": observation.model_dump(mode="json"),
            "ownership": ownership.model_dump(mode="json"), "capabilities": capabilities.model_dump(mode="json")})
        collection_id = "account_" + request_hash
        key = account_key(target)
        async with self.sessions() as session:
            await session.execute("""INSERT INTO option_account_cursor (account_key,broker,environment,account_id)
                VALUES (:key,:broker,:environment,:account) ON DUPLICATE KEY UPDATE account_key=VALUES(account_key)""",
                {"key": key, "broker": target.broker, "environment": target.environment, "account": target.account_id})
            current = await self._row(session, "SELECT * FROM option_account_cursor WHERE account_key=:key FOR UPDATE", {"key": key})
            recovery = observation.recovery_context
            if recovery is not None:
                require(current['generation'] <= recovery.expected_generation, 'EXECUTION_TARGET_CHANGED',
                        'A recovery observation cannot move the physical account connection backwards.')
                if current['generation'] == recovery.expected_generation and current['profile_id'] is not None:
                    self._scope(current, recovery)
            else:
                require(current["generation"] <= target.expected_generation, "EXECUTION_TARGET_CHANGED", "Account generation cannot move backwards.")
            if current["generation"] == target.expected_generation and current["profile_id"] is not None:
                self._scope(current, target)
            # Pre-upgrade snapshots used the broker ID as the collection ID.
            # Exact replay remains readable; new ownership needs a fresh native
            # observation because old payloads may include merged lifecycle history.
            legacy = await self._row(session, """SELECT * FROM option_account_snapshot WHERE account_key=:key AND snapshot_id=:id
                AND snapshot_id<>CONCAT('account_',request_hash)""", {"key": key, "id": observation.snapshot_id})
            if legacy:
                require(legacy["request_hash"] == request_hash, "IDEMPOTENCY_CONFLICT", "Legacy collection requires a fresh broker snapshot for new ownership.")
                self._scope(legacy, target)
                return self._payload(legacy["payload"])
            observation_wire = observation.model_dump(mode="json")
            observation_key = digest([target.model_dump(mode="json"), observation.snapshot_id])
            original = await self._row(session, """SELECT payload,payload_hash FROM option_account_broker_observation
                WHERE account_key=:key AND observation_key=:id""", {"key": key, "id": observation_key})
            if original:
                require(original["payload_hash"] == digest(self._payload(original["payload"])) == digest(observation_wire),
                        "IDEMPOTENCY_CONFLICT", "The same scoped broker snapshot cannot change its original contents.")
            else:
                await session.execute("""INSERT INTO option_account_broker_observation
                    (account_key,observation_key,broker_snapshot_id,payload_hash,payload,created_at)
                    VALUES (:key,:id,:native,:hash,:payload,UTC_TIMESTAMP(6))""",
                    {"key": key, "id": observation_key, "native": observation.snapshot_id,
                     "hash": digest(observation_wire), "payload": canonical_bytes(observation_wire).decode()})
            existing = await self._row(session, "SELECT * FROM option_account_snapshot WHERE account_key=:key AND snapshot_id=:id",
                {"key": key, "id": collection_id})
            if existing:
                require(existing["request_hash"] == request_hash, "IDEMPOTENCY_CONFLICT", "Account snapshot ID has different evidence.")
                self._scope(existing, target)
                return self._payload(existing["payload"])
            as_of = utc_datetime(observation.as_of).replace(tzinfo=None)
            require(current["as_of"] is None or as_of >= current["as_of"], "ACCOUNT_SNAPSHOT_STALE", "Account source checkpoint cannot move backwards.")
            for fee in observation.fees:
                payload = fee.model_dump(mode="json")
                params = {"key": key, "fee": fee.fee_key}
                prior = await self._row(session, """SELECT payload_hash FROM option_account_fee
                    WHERE account_key=:key AND fee_key=:fee""", params)
                if prior:
                    require(prior["payload_hash"] == digest(payload), "FEE_EVIDENCE_CONFLICT", "A native fee activity cannot change contents.")
                else:
                    await session.execute("""INSERT INTO option_account_fee
                        (account_key,fee_key,fee_cash,currency,payload_hash,payload,received_at)
                        VALUES (:key,:fee,:cash,:currency,:hash,:payload,UTC_TIMESTAMP(6))""",
                        {**params, "cash": fee.fee_cash, "currency": fee.currency,
                         "hash": digest(payload), "payload": canonical_bytes(payload).decode()})
            for event in observation.lifecycle_events:
                payload = event.model_dump(mode="json")
                params = {"key": key, "activity": digest([event.source, event.activity_id]), "revision": event.revision}
                prior = await self._row(session, """SELECT payload_hash FROM option_account_lifecycle
                    WHERE account_key=:key AND activity_key=:activity AND revision=:revision""", params)
                if prior:
                    require(prior["payload_hash"] == digest(payload), "LIFECYCLE_REVISION_CONFLICT", "A lifecycle revision cannot change contents.")
                else:
                    await session.execute("""INSERT INTO option_account_lifecycle
                        (account_key,activity_key,revision,payload_hash,payload,effective_at,received_at)
                        VALUES (:key,:activity,:revision,:hash,:payload,:effective,UTC_TIMESTAMP(6))""",
                        {**params, "hash": digest(payload), "payload": canonical_bytes(payload).decode(),
                         "effective": utc_datetime(event.effective_at).replace(tzinfo=None) if event.effective_at is not None else None})
            # An empty later vendor page must not erase an unresolved assignment.
            result = await session.execute("""SELECT a.payload FROM option_account_lifecycle a
                WHERE a.account_key=:key AND NOT EXISTS (SELECT 1 FROM option_account_lifecycle newer
                WHERE newer.account_key=a.account_key AND newer.activity_key=a.activity_key AND newer.revision>a.revision)
                ORDER BY a.activity_key""", {"key": key})
            all_events = [LifecycleEvidence.model_validate(self._payload(row["payload"])) for row in result.mappings().all()]
            result = await session.execute("SELECT payload FROM option_account_fee WHERE account_key=:key ORDER BY sequence", {"key": key})
            all_fees = [AccountFeeEvidence.model_validate(self._payload(row["payload"])) for row in result.mappings().all()]
            # Account balances already include these cash movements. Keep the
            # ledger for reporting; never subtract them again or invent fills.
            complete_observation = BrokerAccountObservation.model_validate({**observation.model_dump(mode="json"),
                "lifecycle_events": [event.model_dump(mode="json") for event in all_events],
                "fees": [fee.model_dump(mode="json") for fee in all_fees]})
            evidence = reconcile_account(complete_observation, ownership)
            reasons = set(evidence.blocking_reasons)
            # Keep corrections even when callbacks arrive out of order. Until
            # all predecessors arrive they are evidence of unresolved activity.
            revisions = await session.execute("SELECT activity_key,revision,payload FROM option_account_lifecycle WHERE account_key=:key", {"key": key})
            revision_rows = list(revisions.mappings().all())
            known = {(row["activity_key"], row["revision"]) for row in revision_rows}
            for row in revision_rows:
                ancestor = self._payload(row["payload"])["correction_of_revision"]
                if ancestor is not None and (row["activity_key"], ancestor) not in known:
                    reasons.add("LIFECYCLE_LINEAGE_UNRESOLVED")
            reasons.update(account_readiness_reasons(observation, ownership, capabilities, now))
            sequence = current["account_sequence"] + 1
            payload = {**evidence.model_dump(mode="json"), "capabilities": capabilities.model_dump(mode="json"),
                "account_sequence": sequence, "complete": not reasons, "blocking_reasons": sorted(reasons),
                "recorded_at": utc_string(now)}
            # Checkpoint includes the permission proof, which is independently versioned.
            payload["checkpoint"] = digest({"evidence": evidence.checkpoint, "capabilities": capabilities.model_dump(mode="json"),
                "account_sequence": sequence, "blocking_reasons": sorted(reasons)})
            await session.execute("""INSERT INTO option_account_snapshot
                (account_key,snapshot_id,account_sequence,request_hash,profile_id,generation,as_of,checkpoint,
                 equity_cash,cash_available,option_buying_power,payload,created_at)
                VALUES (:key,:id,:sequence,:hash,:profile,:generation,:as_of,:checkpoint,
                 :equity,:cash,:bp,:payload,UTC_TIMESTAMP(6))""",
                {"key": key, "id": collection_id, "sequence": sequence, "hash": request_hash,
                 "profile": target.profile_id, "generation": target.expected_generation, "as_of": as_of,
                 "checkpoint": payload["checkpoint"], "equity": observation.equity_cash, "cash": observation.cash_available,
                 "bp": observation.option_buying_power, "payload": canonical_bytes(payload).decode()})
            await session.execute("""UPDATE option_account_cursor SET profile_id=:profile,generation=:generation,
                account_sequence=:sequence,as_of=:as_of,checkpoint=:checkpoint WHERE account_key=:key""",
                {"key": key, "profile": (recovery or target).profile_id, "generation": (recovery or target).expected_generation,
                 "sequence": sequence, "as_of": as_of, "checkpoint": payload["checkpoint"]})
            await self._event(session, key, payload["checkpoint"], {"account_sequence": sequence,
                "execution_target": target.model_dump(mode="json"), "checkpoint": payload["checkpoint"],
                "snapshot_id": observation.snapshot_id, "complete": not reasons, "blocking_reasons": sorted(reasons)})
            return payload

    async def latest(self, target: ExecutionTarget, *, max_age_ms: int = 5000) -> dict:
        require(type(max_age_ms) is int and 0 < max_age_ms <= 5000, "ACCOUNT_FRESHNESS_INVALID", "Account entry evidence age is at most 5000ms.")
        key = account_key(target)
        async with self.sessions() as session:
            row = await self._row(session, """SELECT s.*,c.profile_id AS current_profile,c.generation AS current_generation
                FROM option_account_snapshot s JOIN option_account_cursor c ON c.account_key=s.account_key
                WHERE s.account_key=:key AND s.profile_id=:profile AND s.generation=:generation
                ORDER BY s.account_sequence DESC LIMIT 1""", {"key": key, "profile": target.profile_id, "generation": target.expected_generation})
            self._scope(row, target)
            payload = self._payload(row["payload"])
            if (row['current_profile'], row['current_generation']) != (target.profile_id, target.expected_generation):
                recovery = payload['observation'].get('recovery_context') or {}
                require((recovery.get('profile_id'), recovery.get('expected_generation')) ==
                        (row['current_profile'], row['current_generation']), 'EXECUTION_TARGET_CHANGED',
                        'Historical account reads require a current connection recovery observation.')
            now = self.clock()
            require(0 <= (now - utc_datetime(payload["observation"]["as_of"])).total_seconds() * 1000 <= max_age_ms,
                    "ACCOUNT_SNAPSHOT_STALE", "Stored account snapshot needs broker refresh.")
            require(0 <= (now - utc_datetime(payload["ownership"]["as_of"])).total_seconds() * 1000 <= max_age_ms,
                    "OWNERSHIP_STALE", "Orders ownership checkpoint needs refresh.")
            require(all(0 <= (now - utc_datetime(p["broker_as_of"])).total_seconds() * 1000 <= max_age_ms
                        for p in payload["observation"]["positions"]), "POSITION_SNAPSHOT_STALE", "Broker positions need refresh.")
            require(now < utc_datetime(payload["capabilities"]["valid_until"]), "ACCOUNT_CAPABILITIES_EXPIRED", "Stored account permissions need refresh.")
            return payload

    async def by_checkpoint(self, target: ExecutionTarget, checkpoint: str) -> dict | None:
        async with self.sessions() as session:
            row = await self._row(session, "SELECT * FROM option_account_snapshot WHERE account_key=:key AND checkpoint=:checkpoint",
                {"key": account_key(target), "checkpoint": checkpoint})
            if row is None:
                return None
            self._scope(row, target)
            return self._payload(row["payload"])

    async def lifecycle_events(self, target: ExecutionTarget, *, after_cursor: int = 0, limit: int = 100) -> dict:
        require(type(after_cursor) is int and after_cursor >= 0 and type(limit) is int and 1 <= limit <= 200,
                "CURSOR_INVALID", "Use a nonnegative activity cursor and a limit from 1 to 200.")
        async with self.sessions() as session:
            current = await self._row(session, """SELECT s.* FROM option_account_snapshot s
                WHERE s.account_key=:key AND s.profile_id=:profile AND s.generation=:generation
                ORDER BY s.account_sequence DESC LIMIT 1""", {"key": account_key(target), 'profile':target.profile_id, 'generation':target.expected_generation})
            self._scope(current, target)
            evidence = self._payload(current["payload"])
            capability = evidence["capabilities"]
            require(capability["lifecycle_support"] == "SUPPORTED", "LIFECYCLE_CAPABILITY_UNAVAILABLE", "No supported lifecycle source; an empty page is not evidence of no activity.")
            require(self.clock() < utc_datetime(capability["valid_until"]), "ACCOUNT_CAPABILITIES_EXPIRED", "Lifecycle capability has expired.")
            result = await session.execute("""SELECT sequence,payload FROM option_account_lifecycle
                WHERE account_key=:key AND sequence>:cursor ORDER BY sequence LIMIT :limit""",
                {"key": account_key(target), "cursor": after_cursor, "limit": limit + 1})
            rows = list(result.mappings().all())
            page = rows[:limit]
            return {"events": [{"cursor": row["sequence"], "event": self._payload(row["payload"])} for row in page],
                "next_cursor": page[-1]["sequence"] if page else after_cursor,
                "has_more": len(rows) > limit, "source_complete": evidence["observation"]["lifecycle_complete"],
                "checkpoint": evidence["checkpoint"], "execution_target": target.model_dump(mode="json")}

    async def fees(self, target: ExecutionTarget, *, after_cursor: int = 0, limit: int = 100) -> dict:
        require(type(after_cursor) is int and after_cursor >= 0 and type(limit) is int and 1 <= limit <= 200,
                "CURSOR_INVALID", "Use a nonnegative fee cursor and a limit from 1 to 200.")
        async with self.sessions() as session:
            current = await self._row(session, """SELECT s.* FROM option_account_snapshot s
                WHERE s.account_key=:key AND s.profile_id=:profile AND s.generation=:generation
                ORDER BY s.account_sequence DESC LIMIT 1""", {"key": account_key(target),
                    "profile": target.profile_id, "generation": target.expected_generation})
            self._scope(current, target)
            evidence = self._payload(current["payload"])
            result = await session.execute("""SELECT sequence,fee_key,payload FROM option_account_fee
                WHERE account_key=:key AND sequence>:cursor ORDER BY sequence LIMIT :limit""",
                {"key": account_key(target), "cursor": after_cursor, "limit": limit + 1})
            rows = list(result.mappings().all())
            page = rows[:limit]
            return {"fees": [{"cursor": row["sequence"], "fee_key": row["fee_key"],
                    "fee": self._payload(row["payload"]), "allocation_status":
                    "ALLOCATED" if row["fee_key"] in evidence["ownership"].get("allocated_fee_refs", []) else "UNALLOCATED"} for row in page],
                "next_cursor": page[-1]["sequence"] if page else after_cursor,
                "has_more": len(rows) > limit, "source_complete": evidence["observation"].get("fees_complete", False),
                "quality_reasons": evidence["observation"].get("fee_quality_reasons", []),
                "checkpoint": evidence["checkpoint"], "execution_target": target.model_dump(mode="json")}
