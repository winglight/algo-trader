"""Durable, independently authorized stock dispatch; no automatic native retry."""

from datetime import timedelta, timezone
import logging
from time import monotonic

from algo_trader_broker_sdk.options import OptionScope
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.guarded_dispatch import DispatchAuthorization, StockDispatchCommand, StockDispatchReceipt

from .options_journal import _row

LOGGER = logging.getLogger(__name__)


class StockDispatchRepository:
    def __init__(self, sessions):
        self.sessions = sessions

    @staticmethod
    def _read(stored, command):
        if stored is None: return None
        retained = StockDispatchCommand.model_validate(strict_json_loads(stored["request_payload"]))
        require(stored["request_hash"] == retained.request_hash and retained == command and
                stored["account_key"] == account_key(command.context) and stored["account_id"] == command.context.account_id and
                (stored["order_id"], stored["command_id"], stored["reservation_id"], stored["client_order_id"]) ==
                (command.intent.order_id, command.intent.command_id, command.intent.reservation_id, command.stock.client_order_id),
                "IDEMPOTENCY_CONFLICT", "A durable native command cannot change its account, order or contents.")
        proofs = strict_json_loads(stored["authorization_payload"])
        require(digest(proofs) == stored["authorization_hash"] and set(proofs) == {"ORDERS", "RISK"},
                "DISPATCH_AUTHORIZATION_INVALID", "Retained dispatch proofs changed.")
        for authority, payload in proofs.items():
            proof = DispatchAuthorization.model_validate(payload)
            require(proof.authority == authority and proof.request_hash == command.request_hash,
                    "DISPATCH_AUTHORIZATION_INVALID", "Retained proof belongs to another command.")
        if stored["phase"] == "ACKNOWLEDGED":
            receipt = StockDispatchReceipt.model_validate(strict_json_loads(stored["receipt_payload"]))
            require(digest(receipt.model_dump(mode="json")) == stored["receipt_hash"] and receipt.request_hash == command.request_hash,
                    "DISPATCH_RECEIPT_INVALID", "Retained acknowledgement changed.")
            return receipt
        raise OptionDomainError("EXPOSURE_DISPATCH_UNRESOLVED", "The original order was already attempted and is awaiting a broker callback.", status=503)

    async def receipt(self, command):
        async with self.sessions() as session:
            return self._read(await _row(session, "SELECT * FROM broker_stock_dispatch WHERE account_key=:key AND order_id=:order",
                {"key": account_key(command.context), "order": command.intent.order_id}), command)

    async def begin_send(self, command, proofs):
        target, intent = command.context, command.intent
        async with self.sessions() as session:
            # Use the connection registry's stable row lock before establishing
            # the transaction snapshot or consuming any command identity.
            account = await _row(session, "SELECT * FROM option_broker_account_identity WHERE account_id=:id FOR UPDATE", {"id": target.account_id})
            require(account is not None and account["broker"] == target.broker and account["environment"] == target.environment and
                    account["generation"] == target.expected_generation and account["active_connection_id"] is not None,
                    "CONNECTION_FENCED", "Native command has no current verified connection.")
            connection = await _row(session, "SELECT * FROM option_broker_connection WHERE connection_id=:id", {"id": account["active_connection_id"]})
            require(connection is not None and connection["profile_id"] == target.profile_id and connection["generation"] == target.expected_generation,
                    "CONNECTION_FENCED", "Native command profile changed.")
            key = account_key(target)
            existing = await _row(session, "SELECT * FROM broker_stock_dispatch WHERE account_key=:key AND order_id=:order",
                                   {"key": key, "order": intent.order_id})
            if existing is not None:
                self._read(existing, command)
                raise OptionDomainError("EXPOSURE_DISPATCH_UNRESOLVED", "A concurrent request already submitted this command.", status=503)
            conflict = await _row(session, """SELECT order_id FROM broker_stock_dispatch WHERE account_key=:key AND
                (command_id=:command OR reservation_id=:reservation OR client_order_id=:client) LIMIT 1""",
                {"key": key, "command": intent.command_id, "reservation": intent.reservation_id, "client": command.stock.client_order_id})
            require(conflict is None, "IDEMPOTENCY_CONFLICT", "Native command, reservation and client order ID cannot identify another order.")
            now = (await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            require(set(proofs) == {"ORDERS", "RISK"}, "DISPATCH_AUTHORIZATION_INVALID", "Both independent authorities are required.")
            for authority, proof in proofs.items(): proof.check(command, authority, now)
            encoded = {key: proof.model_dump(mode="json") for key, proof in proofs.items()}
            await session.execute("""INSERT INTO broker_stock_dispatch
                (account_key,account_id,order_id,command_id,reservation_id,client_order_id,request_hash,request_payload,
                 authorization_payload,authorization_hash,phase,created_at,updated_at)
                VALUES (:key,:account,:order,:command,:reservation,:client,:hash,:payload,:proofs,:proof_hash,'SENDING',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
                {"key": key, "account": target.account_id, "order": intent.order_id, "command": intent.command_id,
                 "reservation": intent.reservation_id, "client": command.stock.client_order_id, "hash": command.request_hash,
                 "payload": canonical_bytes(command.model_dump(mode="json")).decode(),
                 "proofs": canonical_bytes(encoded).decode(), "proof_hash": digest(encoded)})
        return now

    async def finish(self, command, receipt=None):
        async with self.sessions() as session:
            stored = await _row(session, "SELECT * FROM broker_stock_dispatch WHERE account_key=:key AND order_id=:order FOR UPDATE",
                                {"key": account_key(command.context), "order": command.intent.order_id})
            require(stored is not None and stored["request_hash"] == command.request_hash and stored["phase"] == "SENDING",
                    "EXPOSURE_DISPATCH_CONFLICT", "Native outcome cannot overwrite another attempt.")
            if receipt is not None:
                require(receipt.request_hash == command.request_hash, "DISPATCH_RECEIPT_INVALID", "Acknowledgement is for another native command.")
            payload = None if receipt is None else receipt.model_dump(mode="json")
            await session.execute("""UPDATE broker_stock_dispatch SET phase=:phase,receipt_payload=:receipt,receipt_hash=:hash,
                updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND order_id=:order""",
                {"key": account_key(command.context), "order": command.intent.order_id, "phase": "UNKNOWN" if receipt is None else "ACKNOWLEDGED",
                 "receipt": None if payload is None else canonical_bytes(payload).decode(), "hash": None if payload is None else digest(payload)})


class GuardedStockDispatch:
    def __init__(self, repository, context, *, orders, risk, clock=None):
        self.repository, self.context, self.orders, self.risk = repository, context, orders, risk
        self.clock = clock

    async def submit(self, command):
        command = StockDispatchCommand.model_validate(command.model_dump(mode="json"))
        old = await self.repository.receipt(command)
        if old is not None: return old
        require(self.orders is not None and self.risk is not None, "DISPATCH_AUTHORITY_UNAVAILABLE", "Orders and Risk must independently authorize dispatch.")
        target = command.context
        scope = OptionScope(protocol_version="options/1.0", execution_target=account_key(target),
            account=target.account_id, environment=target.environment.lower(), profile_id=target.profile_id,
            expected_generation=target.expected_generation)
        active, _ = await self.context.guard(scope)
        expected_adapter = active.manifest().adapter_id
        require(command.expected_adapter_id in {None, expected_adapter},
                "EXECUTION_TARGET_CHANGED", "Dispatch command belongs to another adapter implementation.")
        proofs, started, authorized_at, timer_started = {}, False, None, None
        def check():
            require(set(proofs) == {"ORDERS", "RISK"}, "DISPATCH_AUTHORIZATION_INVALID", "Both current authority proofs are required.")
            require(authorized_at is not None and timer_started is not None,
                    "DISPATCH_AUTHORIZATION_INVALID", "Native send needs the retained database authorization time.")
            # The independent proofs and durable send transaction use the same
            # database clock. Keep checking expiry at the synchronous native
            # boundary with elapsed monotonic time, not another host's clock.
            now = self.clock() if self.clock is not None else authorized_at + timedelta(seconds=monotonic()-timer_started)
            for authority, proof in proofs.items(): proof.check(command, authority, now)
        async def authorize():
            nonlocal started, authorized_at, timer_started
            proofs["ORDERS"] = await self.orders.authorize(command)
            proofs["RISK"] = await self.risk.authorize(command)
            # Start before the database round trip, so lock/commit latency can
            # only shorten the remaining authority lifetime.
            timer_started = monotonic()
            authorized_at = await self.repository.begin_send(command, proofs)
            started = True
            check()
        try:
            result = await self.context.guarded_stock_order(scope, command.stock.to_broker(target),
                authorize=authorize, check_authority=check)
            receipt = StockDispatchReceipt.from_broker(command, result)
            require(receipt.adapter_id == expected_adapter,
                    "DISPATCH_RECEIPT_INVALID", "Native acknowledgement belongs to another adapter.")
            await self.repository.finish(command, receipt)
            return receipt
        except BaseException as exc:
            if started:
                try: await self.repository.finish(command)
                except Exception: LOGGER.exception("Could not persist unknown native dispatch for order %s", command.intent.order_id)
                if isinstance(exc, Exception):
                    raise OptionDomainError("EXPOSURE_DISPATCH_UNRESOLVED", "The original order is awaiting a broker callback. Automatic resubmission is blocked.", status=503) from exc
            raise
