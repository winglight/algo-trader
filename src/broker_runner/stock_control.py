"""Control an admitted cash order, retaining native evidence before release."""

from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import logging

from algo_trader_broker_sdk import SubmissionGate, dataclass_to_payload
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.stock_control import StockControlCommand, StockControlEvidence

from .options_journal import _row

LOGGER = logging.getLogger(__name__)


class StockControlRepository:
    def __init__(self, sessions):
        self.sessions = sessions

    async def original(self, command):
        async with self.sessions() as session:
            state = await _row(session, "SELECT * FROM broker_stock_dispatch WHERE account_key=:key AND order_id=:order",
                {"key": account_key(command.context), "order": command.original.intent.order_id})
            require(state is not None and state["request_hash"] == command.original.request_hash
                    and strict_json_loads(state["request_payload"]) == command.original.model_dump(mode="json"),
                    "DISPATCH_REQUEST_INVALID", "Cash control requires the original retained Runner send.")
            return state

    async def attempted(self, command):
        async with self.sessions() as session:
            state = await _row(session, "SELECT request_hash,request_payload FROM broker_cash_cancel WHERE account_key=:key AND order_id=:order",
                {"key": account_key(command.context), "order": command.original.intent.order_id})
            if state is None:
                return False
            original = StockControlCommand.model_validate(strict_json_loads(state["request_payload"]))
            require(state["request_hash"] == original.request_hash and original.original == command.original,
                    "CONTENT_HASH_CONFLICT", "Retained cancellation belongs to another admitted order.")
            return True

    async def begin(self, command, authority):
        async with self.sessions() as session:
            account = await _row(session, "SELECT * FROM option_broker_account_identity WHERE account_id=:id FOR UPDATE",
                {"id": command.context.account_id})
            require(account is not None and account["broker"] == command.context.broker and account["environment"] == command.context.environment
                    and account["generation"] == command.context.expected_generation
                    and account["active_connection_id"] is not None,
                    "CONNECTION_FENCED", "Cash cancellation requires the current connection generation.")
            connection = await _row(session, "SELECT * FROM option_broker_connection WHERE connection_id=:id",
                {"id": account["active_connection_id"]})
            require(connection is not None and connection["profile_id"] == command.context.profile_id
                    and connection["generation"] == command.context.expected_generation,
                    "CONNECTION_FENCED", "Cash cancellation profile changed.")
            prior = await _row(session, "SELECT order_id FROM broker_cash_cancel WHERE account_key=:key AND order_id=:order",
                {"key": account_key(command.context), "order": command.original.intent.order_id})
            require(prior is None, "CANCEL_RECONCILIATION_REQUIRED", "A previous cancel attempt requires a fresh native read.")
            authority.check(command, datetime.now(timezone.utc))
            proof = authority.model_dump(mode="json")
            await session.execute("""INSERT INTO broker_cash_cancel
                (account_key,account_id,order_id,request_hash,request_payload,authority_payload,authority_hash,phase,created_at)
                VALUES (:key,:account,:order,:hash,:request,:authority,:authority_hash,'SENDING',UTC_TIMESTAMP(6))""",
                {"key": account_key(command.context), "account": command.context.account_id, "order": command.original.intent.order_id,
                 "hash": command.request_hash, "request": canonical_bytes(command.model_dump(mode="json")).decode(),
                 "authority": canonical_bytes(proof).decode(), "authority_hash": digest(proof)})

    async def preparation(self, command, raw):
        require(type(raw) is bytes and 0 < len(raw) <= 1024 * 1024,
                "CANCEL_EVIDENCE_INVALID", "Cancellation preparation must retain original bytes.")
        async with self.sessions() as session:
            state = await _row(session, "SELECT * FROM broker_cash_cancel WHERE account_key=:key AND order_id=:order FOR UPDATE",
                {"key": account_key(command.context), "order": command.original.intent.order_id})
            require(state is not None and state["request_hash"] == command.request_hash
                    and state["phase"] == "SENDING" and state["native_payload"] is None,
                    "CANCEL_RECONCILIATION_REQUIRED", "Cancellation preparation cannot be reused.")
            await session.execute("UPDATE broker_cash_cancel SET native_payload=:raw,native_hash=:hash WHERE account_key=:key AND order_id=:order",
                {"key": account_key(command.context), "order": command.original.intent.order_id,
                 "raw": raw, "hash": sha256(raw).hexdigest()})

    async def finish(self, command, phase):
        async with self.sessions() as session:
            await session.execute("UPDATE broker_cash_cancel SET phase=:phase WHERE account_key=:key AND order_id=:order AND request_hash=:hash",
                {"key": account_key(command.context), "order": command.original.intent.order_id,
                 "hash": command.request_hash, "phase": phase})

    async def retain(self, command, native):
        require(native.state.query == command.native_query(), "EXECUTION_TARGET_CHANGED", "Native evidence changed scope.")
        evidence = StockControlEvidence(command=command, native=dataclass_to_payload(native.state),
            recorded_at=utc_string(datetime.now(timezone.utc)))
        wire = canonical_bytes(evidence.model_dump(mode="json")).decode()
        async with self.sessions() as session:
            await session.execute("""INSERT INTO broker_cash_order_evidence
                (evidence_hash,account_key,account_id,order_id,raw_payload,raw_hash,payload,created_at)
                VALUES (:hash,:key,:account,:order,:raw,:raw_hash,:payload,UTC_TIMESTAMP(6))""",
                {"hash": evidence.evidence_hash, "key": account_key(command.context), "account": command.context.account_id,
                 "order": command.original.intent.order_id, "raw": native.raw_payload,
                 "raw_hash": native.state.raw_hash, "payload": wire})
        return evidence


class GuardedStockControl:
    def __init__(self, dispatch, repository, archive=None):
        self.dispatch, self.repository, self.archive = dispatch, repository, archive

    async def _callback(self, command):
        command = StockControlCommand.model_validate(command.model_dump(mode="json"))
        await self.repository.original(command)
        query = command.native_query()
        runtime = self.dispatch.context
        adapter, verified = await runtime.current_account(runtime.scope(command.context))
        if self.archive is None or command.context.broker not in {"IBKR", "ALPACA"}:
            raise OptionDomainError("CASH_CALLBACK_UNAVAILABLE", "A retained callback is required for this cash order.", status=503)
        from .cash_callback_evidence import alpaca_cash_callback, ib_cash_callback
        interpret = ib_cash_callback if command.context.broker == 'IBKR' else alpaca_cash_callback
        terminal = {"CANCELLED", "EXPIRED", "REJECTED", "FILLED"}
        candidates = await self.archive.recent_for_client(adapter.adapter_id, query.client_order_id)
        matches = [proof for record in candidates if (proof := interpret(query, verified.native_account_ref, record)) is not None]
        if len({proof.state.broker_order_id for proof in matches}) != 1:
            raise OptionDomainError("CASH_CALLBACK_PENDING", "Await an exact uniquely identified native order callback.", status=409)
        final = [proof for proof in matches if proof.state.status in terminal]
        native = max(final, key=lambda proof: (Decimal(proof.state.filled_quantity), proof.state.status == "FILLED")) if final else matches[0]
        checked, _ = await runtime.guard(runtime.scope(command.context))
        require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed during cash-order observation.")
        return native

    async def observe(self, command):
        return await self.repository.retain(command, await self._callback(command))

    async def cancel(self, command):
        command = StockControlCommand.model_validate(command.model_dump(mode="json"))
        before = await self._callback(command)
        if before.state.status in {"CANCEL_PENDING", "CANCELLED", "EXPIRED", "REJECTED", "FILLED"} or await self.repository.attempted(command):
            return await self.repository.retain(command, before)
        require(self.dispatch.orders is not None, "CANCEL_AUTHORITY_UNAVAILABLE", "Orders must authorize the exact original order.")
        runtime, query = self.dispatch.context, command.native_query()
        adapter, verified = await runtime.current_account(runtime.scope(command.context))
        cancel = getattr(adapter, "cancel_cash_order_from_callback", None)
        require(callable(cancel), "CASH_CANCEL_UNAVAILABLE", "Adapter cannot cancel from a retained native callback.")
        adapter.bind_option_account(verified)
        binding = runtime._bound
        authority, started = None, False
        def current():
            require(binding is not None and runtime._bound == binding and runtime._bound_adapter is adapter and runtime.active_adapter() is adapter
                    and runtime.active_profile() == command.context.profile_id and runtime._nonce == binding[0].connection_nonce,
                    "EXECUTION_TARGET_CHANGED", "Connection changed before native cancellation.")
            require(authority is not None, "CANCEL_AUTHORITY_UNAVAILABLE", "Orders cancellation proof is missing.")
            authority.check(command, datetime.now(timezone.utc))
        async def authorize():
            nonlocal authority, started
            checked, _ = await runtime.guard(runtime.scope(command.context))
            require(checked is adapter, "EXECUTION_TARGET_CHANGED", "Adapter changed before cancellation.")
            authority = await self.dispatch.orders.authorize_cash_cancel(command)
            current()
            await self.repository.begin(command, authority)
            started = True
            await runtime.guard(runtime.scope(command.context))
            current()
        async def retain(raw):
            await self.repository.preparation(command, raw)
        gate = SubmissionGate(authorize, current, retain_native=retain)
        try:
            result = await cancel(query, gate, before)
            require(gate.consumed or result == "ALREADY_TERMINAL",
                    "BROKER_SUBMISSION_GUARD_UNAVAILABLE", "Native cancellation did not consume its send gate.")
            if started:
                await self.repository.finish(command, "REQUESTED" if result == "REQUESTED" else "UNKNOWN")
        except BaseException:
            if started:
                try:
                    await self.repository.finish(command, "UNKNOWN")
                except Exception:
                    LOGGER.exception("Could not persist unresolved cash cancellation for order %s", command.original.intent.order_id)
            raise
        finally:
            gate.cancel()
        return await self.repository.retain(command, before)
