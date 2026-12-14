"""Durable raw receipts, exact broker links and transactional option replay.

Only trusted Runner collectors/normalizers call this internal repository. Raw
payloads have credentials removed by their source adapter before receipt. No
HTTP ingress, broker writer or reconciliation-complete assertion is provided.
"""

import logging
from hashlib import sha256
from uuid import uuid4

from ati_shared_sdk.common.change_workers import notify_committed
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.execution_identity import option_execution_key
from ati_shared_sdk.common.options.latency import mark, order_attempt, record as record_timing
from ati_shared_sdk.common.options.models import ExecutionTarget, FeeRevision, Fill, OptionExecutionSpec
from ati_shared_sdk.common.options.order_events import BROKER_FACT, BrokerOrderLinkFact

from .options_fills import OptionFillRepository
from .options_ownership import payload, project_ownership, rows
from .options_progress import ensure_client_reference
from .options_store import lock_account, row
from .options_execution_alias import resolve_execution_alias


LOGGER = logging.getLogger(__name__)


def _reference(value, *, nullable=False):
    require((nullable and value is None) or (type(value) is str and 0 < len(value) <= 128 and value == value.strip()),
            "RAW_REFERENCE_INVALID", "Source references must be exact bounded strings.")


class _PendingFact(Exception):
    pass


class OptionEventInbox:
    def __init__(self, session_factory):
        self.sessions = session_factory
        self.fills = OptionFillRepository(session_factory)

    async def receive(self, target: ExecutionTarget, *, source: str, raw_payload: bytes,
                      native_event_id: str | None = None) -> dict:
        """Commit raw bytes before normalization, retaining repeated native IDs."""
        async with self.sessions() as session:
            account = await lock_account(session, target)
            return await self.receive_in_transaction(session, target, account, source=source, raw_payload=raw_payload, native_event_id=native_event_id)

    async def receive_in_transaction(self, session, target, account, *, source, raw_payload, native_event_id=None):
        """Caller owns the stable account lock and durable consumer cursor."""
        target = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        _reference(source)
        _reference(native_event_id, nullable=True)
        require(type(raw_payload) is bytes and 0 < len(raw_payload) <= 8 * 1024 * 1024,
                "RAW_PAYLOAD_INVALID", "A bounded original redacted byte payload is required.")
        require(account["account_key"] == account_key(target), "EXECUTION_TARGET_CHANGED", "Raw receipt changed its locked account.")
        sequence = account["raw_sequence"] + 1
        require(sequence <= 2**53 - 1, "SEQUENCE_EXHAUSTED", "Raw receive sequence exhausted.")
        receipt = "raw_" + uuid4().hex
        await session.execute("""INSERT INTO option_order_raw_inbox
            (receipt_id,account_key,receive_sequence,source,native_event_id,observed_target,raw_payload,raw_hash,received_at)
            VALUES (:id,:key,:sequence,:source,:native,:target,:raw,:hash,UTC_TIMESTAMP(6))""",
            {"id": receipt, "key": account["account_key"], "sequence": sequence, "source": source, "native": native_event_id,
             "target": canonical_bytes(target.model_dump(mode="json")).decode(), "raw": raw_payload, "hash": sha256(raw_payload).hexdigest()})
        await session.execute("UPDATE option_order_account SET raw_sequence=:sequence WHERE account_key=:key",
            {"sequence": sequence, "key": account["account_key"]})
        account["raw_sequence"] = sequence
        return self._view(await self._receipt(session, target, receipt))

    async def _receipt(self, session, target, identity):
        record = await row(session, "SELECT * FROM option_order_raw_inbox WHERE account_key=:key AND receipt_id=:id",
            {"key": account_key(target), "id": identity})
        if record is None:
            raise OptionDomainError("RAW_RECEIPT_NOT_FOUND", "Raw receipt was not found in this account.", status=404)
        require(record["raw_hash"] == sha256(record["raw_payload"]).hexdigest(), "RAW_AUTHORITY_CONFLICT", "Raw receipt bytes changed.")
        return record

    @staticmethod
    def _view(record):
        return {name: record[name] for name in ("receipt_id", "receive_sequence", "source", "native_event_id",
            "raw_hash", "processing_state", "reason")} | {"result_ref": payload(record["result_ref"])}

    async def get(self, target, receipt_id, *, include_raw=False):
        async with self.sessions() as session:
            await lock_account(session, target)
            record = await self._receipt(session, target, receipt_id)
            result = self._view(record)
            if include_raw:
                result.update(raw_payload=record["raw_payload"], normalized=payload(record["normalized"]), observed_target=payload(record["observed_target"]))
            return result

    async def pending(self, target, *, after_sequence=0, limit=100):
        require(type(after_sequence) is int and 0 <= after_sequence <= 2**53 - 1 and type(limit) is int and 1 <= limit <= 1000,
                "PAGE_INVALID", "A bounded sequence page is required.")
        async with self.sessions() as session:
            # Compact queue discovery; each apply acquires the authoritative lock.
            records = await rows(session, """SELECT receipt_id,receive_sequence,source,native_event_id,raw_hash,
                processing_state,reason,result_ref FROM option_order_raw_inbox
                WHERE account_key=:key AND processing_state<>'APPLIED' AND receive_sequence>:after
                ORDER BY receive_sequence LIMIT :limit""", {"key": account_key(target), "after": after_sequence, "limit": limit})
            return [self._view(record) for record in records]

    async def stage(self, target, receipt_id, fact):
        """Bind one immutable normalized interpretation to an already durable raw receipt."""
        async with self.sessions() as session:
            await lock_account(session, target)
            return await self.stage_in_transaction(session, target, receipt_id, fact)

    async def stage_in_transaction(self, session, target, receipt_id, fact):
        """Caller owns the stable account lock and durable consumer cursor."""
        wire = fact.model_dump(mode="json") if hasattr(fact, "model_dump") else fact
        fact = BROKER_FACT.validate_python(wire)
        wire = fact.model_dump(mode="json")
        content = digest(wire)
        record = await self._receipt(session, target, receipt_id)
        if record["normalized_hash"] is not None:
            require(record["normalized_hash"] == content and digest(payload(record["normalized"])) == content,
                    "RAW_NORMALIZATION_CONFLICT", "A receipt cannot change its normalized interpretation.")
            return self._view(record)
        await session.execute("""UPDATE option_order_raw_inbox SET normalized=:fact,normalized_hash=:hash,
            processing_state='PENDING',reason=NULL WHERE receipt_id=:id""",
            {"id": receipt_id, "fact": canonical_bytes(wire).decode(), "hash": content})
        return self._view(await self._receipt(session, target, receipt_id))

    async def client_reference(self, target, group_id):
        """Also registers older journal groups before a future dispatch can use them."""
        async with self.sessions() as session:
            await lock_account(session, target)
            state = await row(session, "SELECT group_id FROM option_order_group WHERE account_key=:key AND group_id=:id",
                {"key": account_key(target), "id": group_id})
            require(state is not None, "ORDER_GROUP_NOT_FOUND", "Group is not owned by this account.")
            return await ensure_client_reference(session, target, group_id)

    async def _resolve(self, session, target, correlation):
        key, native, client = account_key(target), None, None
        if correlation.client_order_ref is not None:
            client = await row(session, "SELECT * FROM option_order_client_ref WHERE account_key=:key AND client_order_ref=:ref",
                {"key": key, "ref": correlation.client_order_ref})
        if correlation.broker_order_id is not None:
            native = await row(session, """SELECT * FROM option_broker_order_link WHERE account_key=:key
                AND broker_order_session_key=:scope AND broker_order_id=:id""",
                {"key": key, "scope": correlation.broker_order_session_key, "id": correlation.broker_order_id})
        # An unknown explicit client ref must not silently fall back to a native
        # number that might have been reused. Contradictory evidence is retained.
        if native and correlation.client_order_ref is not None:
            require(client is not None and (client["group_id"], client["client_order_ref"]) ==
                    (native["group_id"], native["client_order_ref"]), "BROKER_CORRELATION_CONFLICT", "Client and native order references disagree.")
        if client is None and native is None:
            return None, None
        identity = (client or native)["group_id"]
        state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id", {"key": key, "id": identity})
        require(state is not None, "BROKER_CORRELATION_CONFLICT", "Broker link has no owned group.")
        return state, native

    async def _link(self, session, target, record, fact, state, native):
        correlation = fact.correlation
        leg = None if fact.leg_id is None else await row(session, "SELECT leg_id FROM option_order_leg WHERE group_id=:id AND leg_id=:leg",
            {"id": state["group_id"], "leg": fact.leg_id})
        require(fact.leg_id is None or leg is not None, "BROKER_CORRELATION_CONFLICT", "Broker link references an unknown journal leg.")
        if native:
            require(native["leg_id"] == fact.leg_id, "BROKER_CORRELATION_CONFLICT", "A broker order cannot move between parent and legs.")
        else:
            await session.execute("""INSERT INTO option_broker_order_link
                (link_key,account_key,broker_order_id,broker_order_session_key,group_id,leg_id,client_order_ref,evidence_receipt_id)
                VALUES (:hash,:key,:native,:scope,:group,:leg,:client,:receipt)""",
                {"hash": digest([account_key(target), correlation.broker_order_session_key, correlation.broker_order_id]),
                 "key": account_key(target), "native": correlation.broker_order_id, "scope": correlation.broker_order_session_key,
                 "group": state["group_id"], "leg": fact.leg_id, "client": correlation.client_order_ref, "receipt": record["receipt_id"]})
        return {"order_group_id": state["group_id"], "leg_id": fact.leg_id}

    async def _financial(self, session, target, account, record, fact, state, native):
        legs = await rows(session, "SELECT * FROM option_order_leg WHERE group_id=:id AND contract_id=:contract",
            {"id": state["group_id"], "contract": fact.contract_id})
        require(len(legs) == 1, "BROKER_CORRELATION_CONFLICT", "A financial fact needs one exact canonical journal leg.")
        leg = legs[0]
        require((fact.leg_id is None or fact.leg_id == leg["leg_id"]) and
                (native is None or native["leg_id"] is None or native["leg_id"] == leg["leg_id"]),
                "BROKER_CORRELATION_CONFLICT", "Native execution leg differs from the immutable order link.")
        if fact.kind == "EXECUTION":
            fact = await resolve_execution_alias(session, target, account, record, fact, state, leg)
        prior = await row(session, """SELECT * FROM option_execution_identity WHERE account_key=:key
            AND broker_execution_id=:native AND contract_id=:contract ORDER BY revision DESC LIMIT 1""",
            {"key": account["account_key"], "native": fact.broker_execution_id, "contract": fact.contract_id})
        previous = Fill.model_validate(payload(prior["payload"])) if prior else None
        if previous:
            require((previous.order_group_id, previous.leg_id) == (state["group_id"], leg["leg_id"]),
                    "FILL_IDENTITY_CONFLICT", "Native financial identity cannot move to another group or leg.")
        fill_id = previous.fill_id if previous else "fill_" + option_execution_key(target, fact.broker_execution_id, fact.contract_id)[4:]
        execution_key = option_execution_key(target, fact.broker_execution_id, fact.contract_id)
        owner = await row(session, "SELECT * FROM option_order_effect_owner WHERE execution_key=:key", {"key": execution_key})
        if owner:
            require((owner["account_key"], owner["fill_id"], owner["group_id"], owner["leg_id"]) ==
                    (account["account_key"], fill_id, state["group_id"], leg["leg_id"]),
                    "FEE_IDENTITY_CONFLICT", "Execution and pending fees must retain the same financial attribution.")
        else:
            await session.execute("""INSERT INTO option_order_effect_owner (execution_key,account_key,fill_id,group_id,leg_id)
                VALUES (:execution,:key,:fill,:group,:leg)""", {"execution": execution_key, "key": account["account_key"],
                "fill": fill_id, "group": state["group_id"], "leg": leg["leg_id"]})
        if fact.kind == "FEE":
            fee = FeeRevision(fill_id=fill_id, revision=fact.revision, fee_cash=fact.fee_cash, currency=fact.currency,
                status=fact.status, effective_at=fact.effective_at)
            await self.fills.record_fee_in_transaction(session, target, account, fee=fee, raw_ref=record["receipt_id"])
        else:
            spec = OptionExecutionSpec.model_validate(payload(state["frozen_spec"]))
            contract = next(item.contract for item in spec.legs if item.leg_id == leg["leg_id"])
            require((fact.side, fact.multiplier) == (leg["side"], contract.multiplier),
                    "BROKER_CORRELATION_CONFLICT", "Native side or multiplier differs from the immutable leg.")
            ancestor = None
            if fact.contracts is None:
                proof = await row(session, """SELECT payload FROM option_execution_identity WHERE account_key=:key
                    AND broker_execution_id=:native AND contract_id=:contract AND revision<=:revision
                    ORDER BY revision DESC LIMIT 1""", {"key": account["account_key"], "native": fact.broker_execution_id,
                    "contract": fact.contract_id, "revision": fact.revision})
                if proof is None:
                    return None, "BUST_EXECUTION_UNRESOLVED"
                ancestor = Fill.model_validate(payload(proof["payload"]))
            fill = Fill(fill_id=fill_id, broker_execution_id=fact.broker_execution_id, revision=fact.revision,
                order_group_id=state["group_id"], leg_id=leg["leg_id"], contract_id=fact.contract_id, side=fact.side,
                contracts=fact.contracts if fact.contracts is not None else ancestor.contracts,
                price=fact.price if fact.price is not None else ancestor.price, multiplier=fact.multiplier,
                effective_at=fact.effective_at, source=target.broker, is_bust=fact.is_bust)
            await self.fills.record_fill_in_transaction(session, target, account, order_id=leg["order_id"], fill=fill, raw_ref=record["receipt_id"])
            if not fill.is_bust and (previous is None or previous.is_bust):
                timestamp = mark()
                attempt_id = order_attempt(state['group_id'])
                session.after_commit(lambda: record_timing(LOGGER, attempt_id, 'EXECUTION_RETAINED', timestamp,
                    attempt_id=attempt_id, environment=target.environment, source_at=fill.effective_at))
            from .options_paper_fees import apply_paper_fee
            order = await row(session, 'SELECT adapter_id FROM orders WHERE id=:id', dict(id=leg['order_id']))
            await apply_paper_fee(self.fills, session, target, account, fill, adapter_id=order['adapter_id'])
        return {"fill_id": fill_id, "order_group_id": state["group_id"], "leg_id": leg["leg_id"]}, None

    async def apply(self, target, receipt_id):
        try:
            async with self.sessions() as session:
                account = await lock_account(session, target)
                record = await self._receipt(session, target, receipt_id)
                if record["processing_state"] != "PENDING":
                    return self._view(record)
                wire = payload(record["normalized"])
                require(record["normalized_hash"] == digest(wire), "RAW_AUTHORITY_CONFLICT", "Normalized evidence changed.")
                fact = BROKER_FACT.validate_python(wire)
                components = fact.facts if fact.kind == "BATCH" else [fact]
                results = []
                for component in components:
                    result = await self._apply_component(session, target, account, record, component)
                    require(not results or results[0]["order_group_id"] == result["order_group_id"],
                            "BROKER_BATCH_CONFLICT", "One native frame cannot change ownership between groups.")
                    results.append(result)
                result = {"components": results} if fact.kind == "BATCH" else results[0]
                await session.execute("""UPDATE option_order_raw_inbox SET processing_state='APPLIED',reason=NULL,
                    result_ref=:result,applied_at=UTC_TIMESTAMP(6) WHERE receipt_id=:id""",
                    {"id": receipt_id, "result": canonical_bytes(result).decode()})
                # Clearing a pending receipt changes the account's dispatch
                # readiness even if the native fact was already projected.
                notify_committed(session, 'orders.options.facts', account['account_key'])
                return self._view(await self._receipt(session, target, receipt_id))
        except _PendingFact as exc:
            # Roll back every component (including links and provisional effect
            # owners) before recording why this original frame still waits.
            async with self.sessions() as session:
                await lock_account(session, target)
                record = await self._receipt(session, target, receipt_id)
                if record["processing_state"] == "PENDING":
                    await session.execute("UPDATE option_order_raw_inbox SET reason=:reason WHERE receipt_id=:id",
                        {"id": receipt_id, "reason": str(exc)})
                    record["reason"] = str(exc)
                return self._view(record)
        except OptionDomainError as exc:
            if exc.code == "RAW_RECEIPT_NOT_FOUND":
                raise
            # Financial transaction has rolled back. Preserve rejected evidence
            # separately; never overwrite another worker's successful commit.
            async with self.sessions() as session:
                await lock_account(session, target)
                record = await row(session, "SELECT * FROM option_order_raw_inbox WHERE account_key=:key AND receipt_id=:id",
                    {"key": account_key(target), "id": receipt_id})
                if record is None:
                    raise
                if record["processing_state"] != "APPLIED":
                    await session.execute("UPDATE option_order_raw_inbox SET processing_state='QUARANTINED',reason=:reason WHERE receipt_id=:id",
                        {"id": receipt_id, "reason": exc.code})
                    record.update(processing_state="QUARANTINED", reason=exc.code)
                return self._view(record)

    async def _apply_component(self, session, target, account, record, fact):
        state, native = await self._resolve(session, target, fact.correlation)
        if state is None:
            if fact.kind == 'EXECUTION' and record['source'] == 'IB_OPTION_CALLBACK':
                from .options_external_close import already_booked
                booked = await already_booked(session, target, record, fact)
                if booked is not None:
                    return booked
            raise _PendingFact("BROKER_CORRELATION_PENDING")
        if fact.kind in {"LEG_LINK", "LEG_STATUS"}:
            leg = await rows(session, "SELECT leg_id FROM option_order_leg WHERE group_id=:id AND contract_id=:contract",
                {"id": state["group_id"], "contract": fact.contract_id})
            require(len(leg) == 1, "BROKER_CORRELATION_CONFLICT", "Child link requires one exact canonical journal leg.")
            if fact.kind == "LEG_STATUS":
                require(native is None or native["leg_id"] in (None, leg[0]["leg_id"]),
                        "BROKER_CORRELATION_CONFLICT", "Native child status belongs to a different leg.")
                # Durable normalized receipt/result retains the observation.
                # Child status never terminates the parent or invents a fill.
                return {"order_group_id": state["group_id"], "leg_id": leg[0]["leg_id"],
                        "native_status": fact.status, "effective_at": fact.effective_at}
            fact = BrokerOrderLinkFact(kind="LINK", correlation=fact.correlation, leg_id=leg[0]["leg_id"])
        if fact.kind == "LINK":
            return await self._link(session, target, record, fact, state, native)
        if fact.kind == "STATUS":
            if native and native["leg_id"] is not None:
                count = await row(session, "SELECT COUNT(*) AS n FROM option_order_leg WHERE group_id=:id", {"id": state["group_id"]})
                require(count["n"] == 1, "BROKER_PARENT_REQUIRED", "One leg's status cannot terminate a combination.")
            # Progress consumes a set of observed parent statuses. A repeated
            # completed-order response adds no new financial state. Preserve
            # its full raw/normalized receipt, but do not replay ownership.
            observed = await row(session, 'SELECT receipt_id FROM option_order_status_fact WHERE group_id=:id AND status=:status LIMIT 1',
                                 {'id':state['group_id'],'status':fact.status})
            if observed is not None:
                return {'order_group_id':state['group_id'],'duplicate_status':True}
            await session.execute("""INSERT INTO option_order_status_fact (receipt_id,group_id,status,effective_at)
                VALUES (:receipt,:group,:status,:time)""",
                {"receipt": record["receipt_id"], "group": state["group_id"], "status": fact.status,
                 "time": utc_datetime(fact.effective_at).replace(tzinfo=None)})
            await project_ownership(session, target)
            return {"order_group_id": state["group_id"]}
        result, reason = await self._financial(session, target, account, record, fact, state, native)
        if result is None:
            raise _PendingFact(reason)
        return result
