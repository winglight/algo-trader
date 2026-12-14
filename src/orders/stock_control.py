"""Retain admitted cash-order control and independently queryable terminal proof."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.exposure import ExposureRelease
from ati_shared_sdk.common.options.models import Reservation
from ati_shared_sdk.common.options.stock_control import (
    StockControlCommand, StockControlAuthorization, StockControlEvidence,
    StockTerminalQuery, StockTerminalEvidence,
)

from .options_store import lock_account, row


class CashControlRepository:
    def __init__(self, dispatch):
        self.dispatch, self.sessions = dispatch, dispatch.sessions

    async def pending(self, target, *, after_order_id=0, through_order_id=None, limit=100):
        require(type(after_order_id) is int and after_order_id >= 0 and type(limit) is int and 1 <= limit <= 100,
                "CASH_CONTROL_INVALID", "Cash callback settlement requires a bounded order page.")
        async with self.sessions() as session:
            result = await session.execute("""SELECT order_id FROM order_exposure_dispatch
                WHERE account_key=:key AND order_id>:after_id AND phase IN ('SENDING','ACKNOWLEDGED','UNKNOWN')
                  AND (:through_id IS NULL OR order_id<=:through_id)
                  AND native_dispatch_hash IS NOT NULL AND settlement_receipt IS NULL
                  AND NOT EXISTS (SELECT 1 FROM order_cash_reflection r WHERE r.account_key=order_exposure_dispatch.account_key
                    AND r.order_id=order_exposure_dispatch.order_id AND r.receipt IS NOT NULL)
                ORDER BY order_id LIMIT :limit""",
                {"key": account_key(target), "after_id": after_order_id, "through_id": through_order_id, "limit": limit})
            return [value["order_id"] for value in result.mappings().all()]

    async def prepare(self, order_id, target):
        async with self.sessions() as session:
            await lock_account(session, target)
            original = self.dispatch._read(await row(session,
                "SELECT * FROM order_exposure_dispatch WHERE order_id=:order", {"order": order_id}))
            require(account_key(target) == original["account_key"] and original.get("native_dispatch") is not None,
                    "CASH_CONTROL_UNAVAILABLE", "Cash control requires the retained original send in this financial account.")
            require(original["phase"] in {"SENDING", "ACKNOWLEDGED", "UNKNOWN"},
                    "CASH_CONTROL_UNAVAILABLE", "An unsent admission requires its own reconciliation.")
            command = StockControlCommand(context=target, command_id="cash-control-" + str(uuid4()),
                original=original["native_dispatch"], instrument_id=original["request"].claim.contract_deltas[0].instrument_id,
                broker_order_id=None, expires_at=utc_string(datetime.now(timezone.utc) + timedelta(seconds=30)))
            await session.execute("""INSERT INTO order_cash_control
                (request_hash,account_key,order_id,request_payload,created_at)
                VALUES (:hash,:key,:order,:payload,UTC_TIMESTAMP(6))""",
                {"hash": command.request_hash, "key": account_key(target), "order": order_id,
                 "payload": canonical_bytes(command.model_dump(mode="json")).decode()})
            return command

    async def _original(self, session, command):
        retained = await row(session, "SELECT * FROM order_cash_control WHERE request_hash=:hash",
            {"hash": command.request_hash})
        require(retained is not None and strict_json_loads(retained["request_payload"]) == command.model_dump(mode="json")
                and retained["account_key"] == account_key(command.context) and retained["order_id"] == command.original.intent.order_id,
                "CASH_CONTROL_INVALID", "Orders has not prepared this exact cancellation.")
        original = self.dispatch._read(await row(session,
            "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order",
            {"key": account_key(command.context), "order": command.original.intent.order_id}))
        require(original.get("native_dispatch") == command.original
                and original["request"].claim.contract_deltas[0].instrument_id == command.instrument_id,
                "CASH_CONTROL_INVALID", "Cash control changed the admitted instrument or original order.")
        return original

    async def authorize(self, command):
        async with self.sessions() as session:
            await lock_account(session, command.context)
            await self._original(session, command)
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            deadline = min(now + timedelta(seconds=2), utc_datetime(command.expires_at))
            require(now < deadline, "DISPATCH_AUTHORIZATION_EXPIRED", "Cash cancellation command has expired.")
            return StockControlAuthorization(request_hash=command.request_hash,
                checked_at=utc_string(now), valid_until=utc_string(deadline))

    async def _no_fills(self, session, order_id):
        order = await row(session, "SELECT filled_quantity,status FROM orders WHERE id=:order FOR UPDATE", {"order": order_id})
        require(order is not None and order["filled_quantity"] in {None, 0} and order["status"] != "Filled",
                "EXPOSURE_UNRESOLVED", "Local order observations include fills.")
        fill = await row(session, "SELECT id FROM order_fills WHERE order_id=:order AND (quantity IS NULL OR quantity<>0) LIMIT 1",
            {"order": order_id})
        require(fill is None, "EXPOSURE_UNRESOLVED", "Local execution evidence conflicts with zero native fills.")

    async def retain_terminal(self, evidence):
        evidence = StockControlEvidence.model_validate(evidence.model_dump(mode="json")).require_zero_terminal()
        command = evidence.command
        async with self.sessions() as session:
            await lock_account(session, command.context)
            await self._original(session, command)
            await self._no_fills(session, command.original.intent.order_id)
            await session.execute("""INSERT INTO order_cash_terminal
                (evidence_hash,account_key,order_id,evidence_payload,created_at)
                VALUES (:hash,:key,:order,:payload,UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE evidence_hash=evidence_hash""",
                {"hash": evidence.evidence_hash, "key": account_key(command.context), "order": command.original.intent.order_id,
                 "payload": canonical_bytes(evidence.model_dump(mode="json")).decode()})
        return StockTerminalQuery(context=command.context, order_id=command.original.intent.order_id,
            reservation_id=command.original.intent.reservation_id, evidence_ref=evidence.evidence_hash)

    async def terminal(self, query):
        async with self.sessions() as session:
            await lock_account(session, query.context)
            stored = await row(session, "SELECT * FROM order_cash_terminal WHERE evidence_hash=:hash AND account_key=:key AND order_id=:order",
                {"hash": query.evidence_ref, "key": account_key(query.context), "order": query.order_id})
            require(stored is not None, "EXPOSURE_TERMINAL_INVALID", "Orders has no retained terminal proof for this order.")
            evidence = StockControlEvidence.model_validate(strict_json_loads(stored["evidence_payload"]))
            require(evidence.evidence_hash == query.evidence_ref, "CONTENT_HASH_CONFLICT", "Retained terminal evidence changed.")
            await self._original(session, evidence.command)
            await self._no_fills(session, query.order_id)
            return StockTerminalEvidence(query=query, native_evidence=evidence,
                order_payload_hash=evidence.command.original.intent.order_payload_hash,
                checked_at=utc_string(datetime.now(timezone.utc)))

    async def complete(self, evidence, receipt):
        evidence = StockControlEvidence.model_validate(evidence.model_dump(mode="json")).require_zero_terminal()
        receipt = Reservation.model_validate(receipt.model_dump(mode="json"))
        command = evidence.command
        async with self.sessions() as session:
            await lock_account(session, command.context)
            original = await self._original(session, command)
            require(receipt.execution_target == command.original.context and receipt.reservation_id == original["reservation_id"]
                    and receipt.claim_hash == original["receipt"].claim_hash and receipt.status == "RELEASED"
                    and receipt.bound_legacy_order_id == str(command.original.intent.order_id)
                    and receipt.bound_order_group_id is None and decimal_value(receipt.remaining_bp_cash) == 0,
                    "EXPOSURE_TERMINAL_INVALID", "Risk has not released this exact admitted order.")
            await self._no_fills(session, command.original.intent.order_id)
            if original.get("settlement") is not None:
                require(original["settlement"] == receipt, "EXPOSURE_TERMINAL_INVALID", "Settlement receipt cannot change.")
                return
            terminal = await row(session, "SELECT evidence_hash FROM order_cash_terminal WHERE evidence_hash=:hash",
                {"hash": evidence.evidence_hash})
            require(terminal is not None, "EXPOSURE_TERMINAL_INVALID", "Orders must retain the terminal proof before settlement.")
            wire = receipt.model_dump(mode="json")
            await session.execute("""UPDATE order_exposure_dispatch
                SET terminal_evidence_ref=:evidence,settlement_receipt=:receipt,settlement_receipt_hash=:hash,
                    version=version+1,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND order_id=:order""",
                {"key": account_key(command.context), "order": command.original.intent.order_id,
                 "evidence": evidence.evidence_hash, "receipt": canonical_bytes(wire).decode(), "hash": digest(wire)})
            await session.execute("UPDATE orders SET status=:status,remaining_quantity=0 WHERE id=:order",
                {"order": command.original.intent.order_id,
                 "status": "Rejected" if evidence.state.status == "REJECTED" else "Cancelled"})
            from .cash_reduction import CashReductionRepository
            from .delivery_close import DeliveryCloseRepository
            await CashReductionRepository(self.dispatch).settle(session, command.context,
                command.original.intent.order_id, Decimal(0), evidence.evidence_hash)
            await DeliveryCloseRepository(self.dispatch).settle(session, command.context,
                command.original.intent.order_id, Decimal(0), evidence.evidence_hash)


async def cancel_admitted(admission, order_id, runner):
    return await settle_admitted(admission, order_id, runner, cancel=True)


async def settle_admitted(admission, order_id, runner, *, cancel=False, target=None):
    require(runner is not None and admission.risk is not None and admission.guard is not None,
            "CASH_CONTROL_UNAVAILABLE", "Admitted cancellation requires Runner, Risk and a current connection guard.")
    target = target or await runner.current_option_context()
    await admission.guard.guard(target)
    repository = CashControlRepository(admission.repository)
    command = await repository.prepare(order_id, target)
    evidence = await runner.control_admitted_stock(command, cancel=cancel)
    await admission.guard.guard(target)
    state = evidence.state
    if state.status in {"CANCELLED", "EXPIRED", "REJECTED"} and state.filled_quantity is not None and decimal_value(state.filled_quantity) == 0:
        query = await repository.retain_terminal(evidence)
        reservation = await admission.risk.get(query.reservation_id, target)
        if reservation.status != "RELEASED":
            reservation = await admission.risk.release(query.reservation_id, ExposureRelease(context=target,
                command_id="cash-terminal-" + digest([query.reservation_id, query.evidence_ref]),
                expected_version=reservation.resource_version, reason="NATIVE_TERMINAL_ZERO_FILLS",
                orders_evidence_ref=query.evidence_ref))
        await repository.complete(evidence, reservation)
    elif state.status in {"FILLED", "CANCELLED", "EXPIRED", "REJECTED"} and state.filled_quantity is not None and decimal_value(state.filled_quantity) > 0:
        from .stock_reflection import CashReflectionRepository
        from ati_shared_sdk.common.options.exposure import ExposureReflect
        reflection = CashReflectionRepository(admission.repository)
        query = await reflection.prepare_reflection(evidence)
        reservation = await admission.risk.get(query.reservation_id, target)
        if reservation.status != "REFLECTED":
            reservation = await admission.risk.reflect(query.reservation_id, ExposureReflect(context=query.context,
                command_id="cash-reflect-" + digest([query.reservation_id, query.evidence_ref]),
                expected_version=reservation.resource_version, orders_evidence_ref=query.evidence_ref))
        await reflection.complete_reflection(query, reservation)
    return evidence
