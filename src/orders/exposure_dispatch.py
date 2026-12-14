"""Durable legacy order admission before the broker side effect.

The planner is a server-owned account-policy/estimator port. None means that
policy has explicitly determined the account is outside coordinated admission;
errors and unknown policy must never be converted into None.
"""

from dataclasses import fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
import logging
from typing import Mapping, Protocol
from uuid import uuid4
from ati_shared_sdk.common.change_workers import notify_committed

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.cash_exposure import CashAdmissionPolicy, CashExposureEstimate, estimate_cash_order
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exposure import ExposureCommit, ExposureReserve
from ati_shared_sdk.common.options.models import Reservation
from ati_shared_sdk.common.options.guarded_dispatch import DispatchAuthorization, ExposureSendIntent, StockDispatchCommand

from .options_store import lock_account, row

LOGGER = logging.getLogger(__name__)


def _wire(value):
    # Legacy order DTOs contain floats. Pin their actual normalized values as
    # decimal strings for the hash; never feed float arithmetic into admission.
    if isinstance(value, Enum): return value.value
    if isinstance(value, (float, Decimal)): return decimal_string(Decimal(str(value)))
    if isinstance(value, Mapping): return {key: _wire(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)): return [_wire(item) for item in value]
    return value


def submission_hash(submission):
    return digest({field.name: _wire(getattr(submission, field.name)) for field in fields(submission)})


class ExposurePlanPort(Protocol):
    async def plan(self, order, submission, *, modification: bool) -> ExposureReserve | None: ...


class ExposureDispatchRepository:
    def __init__(self, sessions):
        self.sessions = sessions

    async def has_order(self, order_id):
        async with self.sessions() as session:
            return await row(session, "SELECT order_id FROM order_exposure_dispatch WHERE order_id=:order", {"order": order_id}) is not None

    @staticmethod
    def _read(value):
        require(value is not None, "EXPOSURE_DISPATCH_NOT_FOUND", "Admission dispatch is missing.")
        result = dict(value)
        request = ExposureReserve.model_validate(strict_json_loads(result["request_payload"]))
        require(digest(request.model_dump(mode="json")) == result["request_hash"] and
                account_key(request.claim.execution_target) == result["account_key"] and
                request.claim.command_id == result["command_id"] and request.order_payload_hash == result["order_payload_hash"],
                "EXPOSURE_DISPATCH_CONFLICT", "Retained admission request changed.")
        result["request"] = request
        evidence = result.get("estimation_evidence")
        require((evidence is None) == (result.get("estimation_hash") is None),
                "EXPOSURE_DISPATCH_CONFLICT", "Estimation evidence and hash must be retained together.")
        if evidence is not None:
            evidence = strict_json_loads(evidence)
            require(digest(evidence) == result["estimation_hash"] and set(evidence) == {"estimate", "policy"},
                    "EXPOSURE_DISPATCH_CONFLICT", "Retained estimation evidence changed.")
            estimate = CashExposureEstimate.model_validate(evidence["estimate"])
            policy = CashAdmissionPolicy.model_validate(evidence["policy"])
            reproduced = estimate_cash_order(estimate.order, estimate.instrument, estimate.fees,
                now=max(utc_datetime(estimate.instrument.as_of), utc_datetime(estimate.fees.as_of)),
                delivery_close=estimate.estimation_source == 'delivery-owned-close-v1')
            claim = request.claim
            require(reproduced == estimate and policy.enabled and policy.context == claim.execution_target and
                    policy.fees == estimate.fees and estimate.order.context == claim.execution_target and
                    estimate.order.order_payload_hash == request.order_payload_hash and
                    (estimate.required_cash, estimate.required_buying_power, estimate.incremental_max_loss_cash,
                     estimate.estimation_source, estimate.estimation_as_of) ==
                    (claim.required_cash, claim.required_buying_power, claim.incremental_max_loss_cash,
                     claim.estimation_source, claim.estimation_as_of) and
                    claim.expires_at == utc_string(min(utc_datetime(estimate.expires_at), utc_datetime(policy.expires_at))) and
                    len(claim.contract_deltas) == 1 and
                    (claim.contract_deltas[0].instrument_id, claim.contract_deltas[0].asset_class, claim.contract_deltas[0].signed_quantity) ==
                    (estimate.order.instrument_id, estimate.order.asset_class, decimal_string(decimal_value(estimate.order.quantity) *
                        (-1 if estimate.order.side == "SELL" else 1))),
                    "EXPOSURE_DISPATCH_CONFLICT", "Retained cash estimate does not reproduce the admitted claim.")
            result["estimate"], result["policy"] = estimate, policy
        if result["reservation_receipt"] is not None:
            receipt = Reservation.model_validate(strict_json_loads(result["reservation_receipt"]))
            require(digest(receipt.model_dump(mode="json")) == result["receipt_hash"] and
                    receipt.execution_target == request.claim.execution_target and
                    receipt.reservation_id == result["reservation_id"] and receipt.claim_hash == digest(request.claim.model_dump(mode="json")),
                    "EXPOSURE_DISPATCH_CONFLICT", "Retained reservation receipt changed.")
            result["receipt"] = receipt
        if result.get("native_dispatch_payload") is not None:
            native = StockDispatchCommand.model_validate(strict_json_loads(result["native_dispatch_payload"]))
            require(native.request_hash == result.get("native_dispatch_hash"), "EXPOSURE_DISPATCH_CONFLICT", "Retained native dispatch changed.")
            ExposureDispatchRepository._match_native(result, native)
            result["native_dispatch"] = native
        else:
            require(result.get("native_dispatch_hash") is None, "EXPOSURE_DISPATCH_CONFLICT", "Native dispatch payload is missing.")
        settlement = result.get("settlement_receipt")
        if settlement is not None:
            receipt = Reservation.model_validate(strict_json_loads(settlement))
            require(digest(receipt.model_dump(mode="json")) == result.get("settlement_receipt_hash")
                    and result.get("terminal_evidence_ref") is not None
                    and receipt.execution_target == request.claim.execution_target
                    and receipt.reservation_id == result["reservation_id"] and receipt.status == "RELEASED"
                    and receipt.claim_hash == digest(request.claim.model_dump(mode="json"))
                    and receipt.bound_legacy_order_id == str(result["order_id"])
                    and receipt.bound_order_group_id is None and decimal_value(receipt.remaining_bp_cash) == 0,
                    "EXPOSURE_DISPATCH_CONFLICT", "Retained terminal settlement changed.")
            result["settlement"] = receipt
        else:
            require(result.get("settlement_receipt_hash") is None and result.get("terminal_evidence_ref") is None,
                    "EXPOSURE_DISPATCH_CONFLICT", "Settlement receipt and terminal reference must be retained together.")
        return result

    @staticmethod
    def _match_native(stored, command):
        claim, intent = stored["request"].claim, command.intent
        require((intent.context, intent.order_id, intent.command_id, intent.reservation_id, intent.order_payload_hash,
                 intent.claim_hash, intent.account_checkpoint, intent.expires_at) ==
                (claim.execution_target, stored["order_id"], claim.command_id, stored["reservation_id"], stored["order_payload_hash"],
                 digest(claim.model_dump(mode="json")), stored["request"].account_checkpoint, claim.expires_at),
                "EXPOSURE_DISPATCH_CONFLICT", "Native request is not this order's immutable admission.")
        require(claim.owner_domain in {"LEGACY", "MANUAL"} and
                ((claim.opening_or_reducing == "OPENING" and command.stock.side == "BUY") or
                 (claim.opening_or_reducing == "REDUCING" and claim.reduction_ref is not None and
                  (command.stock.side == "SELL" or (claim.estimation_source == 'delivery-owned-close-v1' and command.stock.position_effect == 'CLOSE')))) and
                len(claim.contract_deltas) == 1 and claim.contract_deltas[0].asset_class == "US_EQUITY" and
                decimal_value(claim.contract_deltas[0].signed_quantity) == decimal_value(command.stock.quantity) *
                    (-1 if command.stock.side == "SELL" else 1),
                "EXPOSURE_DISPATCH_CONFLICT", "Native stock order does not match admitted exposure.")
        if stored.get("estimate") is not None:
            estimate, stock = stored["estimate"].order, command.stock
            require((estimate.symbol, estimate.side, estimate.quantity, estimate.order_type, estimate.limit_price, estimate.currency,
                     estimate.position_effect) == (stock.symbol, stock.side, stock.quantity, stock.order_type, stock.limit_price,
                     stock.currency, stock.position_effect), "EXPOSURE_DISPATCH_CONFLICT", "Native order differs from retained cash calculation.")

    async def bind_native(self, command):
        command = StockDispatchCommand.model_validate(command.model_dump(mode="json"))
        params = {"key": account_key(command.context), "order": command.intent.order_id}
        async with self.sessions() as session:
            await lock_account(session, command.context)
            stored = self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))
            require(stored["phase"] == "SENDING", "EXPOSURE_DISPATCH_UNRESOLVED", "Only a claimed send can bind its native payload.")
            self._match_native(stored, command)
            order = await row(session, "SELECT adapter_id FROM orders WHERE id=:id FOR UPDATE", {"id": command.intent.order_id})
            require(order is not None, "DISPATCH_RECEIPT_INVALID", "Dispatch requires its retained order.")
            # The command is already bound to this order's immutable economic
            # claim above. Connection implementation identity belongs to Runner.
            if stored.get("native_dispatch") is not None:
                require(stored["native_dispatch"] == command, "IDEMPOTENCY_CONFLICT", "Native dispatch is immutable.")
                return
            await session.execute("""UPDATE order_exposure_dispatch SET native_dispatch_payload=:payload,native_dispatch_hash=:hash,
                version=version+1,updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND order_id=:order""",
                {**params, "hash": command.request_hash, "payload": canonical_bytes(command.model_dump(mode="json")).decode()})

    async def authorize_dispatch(self, command):
        params = {"key": account_key(command.context), "order": command.intent.order_id}
        async with self.sessions() as session:
            await lock_account(session, command.context)
            stored = self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))
            require(stored["phase"] == "SENDING" and stored.get("native_dispatch") == command,
                    "EXPOSURE_DISPATCH_UNRESOLVED", "Orders has no active send for this exact native payload.")
            if stored["request"].claim.reduction_ref is not None:
                from .cash_reduction import CashReductionRepository
                from .delivery_close import DeliveryCloseRepository
                from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery
                repository = (DeliveryCloseRepository(self) if stored['request'].claim.estimation_source == 'delivery-owned-close-v1'
                              else CashReductionRepository(self))
                proof = await repository._proof(session, CashReductionQuery(context=command.context,
                    reduction_ref=stored["request"].claim.reduction_ref))
                require(proof.allocation.order_id == command.intent.order_id and
                        proof.allocation.order_payload_hash == command.intent.order_payload_hash,
                        "CASH_OWNERSHIP_INVALID", "Closing allocation belongs to another send.")
            clock = await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
            now = clock["now"].replace(tzinfo=timezone.utc)
            deadline = min(now + timedelta(seconds=2), utc_datetime(command.intent.expires_at))
            require(now < deadline, "DISPATCH_AUTHORIZATION_EXPIRED", "Order estimate expired before dispatch.")
            return DispatchAuthorization(authority="ORDERS", request_hash=command.request_hash,
                checked_at=utc_string(now), valid_until=utc_string(deadline))

    async def get(self, target, order_id):
        async with self.sessions() as session:
            value = await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order",
                              {"key": account_key(target), "order": order_id})
            return self._read(value) if value else None

    async def prepare(self, order_id, request, *, estimation_evidence=None, policy_evidence=None):
        request = ExposureReserve.model_validate(request.model_dump(mode="json"))
        target = request.claim.execution_target
        require(type(order_id) is int and order_id > 0, "EXPOSURE_DISPATCH_INVALID", "A persisted order is required.")
        params = {"key": account_key(target), "order": order_id}
        require((estimation_evidence is None) == (policy_evidence is None), "EXPOSURE_ESTIMATE_INVALID", "Estimate and policy must be supplied together.")
        evidence = None if estimation_evidence is None else {"estimate": estimation_evidence.model_dump(mode="json"), "policy": policy_evidence}
        async with self.sessions() as session:
            await lock_account(session, target)
            from .exposure_adjustment import require_no_adjustment
            await require_no_adjustment(session, target, order_id)
            existing = await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params)
            if existing:
                require(existing["request_hash"] == digest(request.model_dump(mode="json")),
                        "IDEMPOTENCY_CONFLICT", "Order admission is bound to its original input.")
                require(evidence is None or existing.get("estimation_hash") == digest(evidence),
                        "IDEMPOTENCY_CONFLICT", "Retained estimate and policy are immutable.")
                return self._read(existing)
            used = await row(session, "SELECT order_id FROM order_exposure_dispatch WHERE account_key=:key AND command_id=:command",
                             {"key": params["key"], "command": request.claim.command_id})
            require(used is None, "IDEMPOTENCY_CONFLICT", "Admission command belongs to another order.")
            await session.execute("""INSERT INTO order_exposure_dispatch
                (account_key,order_id,command_id,request_hash,request_payload,order_payload_hash,estimation_hash,estimation_evidence,phase,version,updated_at)
                VALUES (:key,:order,:command,:hash,:payload,:order_hash,:estimate_hash,:estimate,'PREPARED',1,UTC_TIMESTAMP(6))""",
                {**params, "command": request.claim.command_id, "hash": digest(request.model_dump(mode="json")),
                 "payload": canonical_bytes(request.model_dump(mode="json")).decode(), "order_hash": request.order_payload_hash,
                 "estimate_hash": None if evidence is None else digest(evidence),
                 "estimate": None if evidence is None else canonical_bytes(evidence).decode()})
            return self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))

    async def record_reservation(self, target, order_id, receipt):
        receipt = Reservation.model_validate(receipt.model_dump(mode="json"))
        params = {"key": account_key(target), "order": order_id}
        async with self.sessions() as session:
            await lock_account(session, target)
            current = self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))
            request = current["request"]
            require(receipt.execution_target == target and receipt.claim_hash == digest(request.claim.model_dump(mode="json")) and
                    receipt.command_id == request.claim.command_id and receipt.owner_domain == request.claim.owner_domain and
                    receipt.owner_id == request.claim.owner_id and receipt.account_checkpoint == request.account_checkpoint,
                    "EXPOSURE_DISPATCH_CONFLICT", "Risk receipt belongs to another admission.")
            encoded = receipt.model_dump(mode="json")
            if current["reservation_receipt"] is not None:
                require(current["receipt_hash"] == digest(encoded), "EXPOSURE_DISPATCH_CONFLICT", "Reserve receipt is immutable.")
                return current
            require(current["phase"] == "PREPARED" and receipt.status == "HELD", "EXPOSURE_DISPATCH_CONFLICT", "Expected original held receipt.")
            await session.execute("""UPDATE order_exposure_dispatch SET phase='RESERVED',reservation_id=:reservation,
                receipt_hash=:hash,reservation_receipt=:receipt,version=version+1,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND order_id=:order""",
                {**params, "reservation": receipt.reservation_id, "hash": digest(encoded), "receipt": canonical_bytes(encoded).decode()})
            return self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))

    async def begin_send(self, target, order_id, receipt):
        """Only one worker may cross this durable boundary; SENDING has no TTL."""
        receipt = Reservation.model_validate(receipt.model_dump(mode="json"))
        params = {"key": account_key(target), "order": order_id}
        async with self.sessions() as session:
            await lock_account(session, target)
            from .exposure_adjustment import require_no_adjustment
            await require_no_adjustment(session, target, order_id)
            current = self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))
            require(current["phase"] == "RESERVED", "EXPOSURE_DISPATCH_UNRESOLVED", "An order that crossed the send boundary cannot be sent again.")
            require(receipt.execution_target == target and receipt.status == "COMMITTED" and
                    receipt.reservation_id == current["reservation_id"] and receipt.claim_hash == current["receipt"].claim_hash and
                    receipt.owner_domain in {"LEGACY", "MANUAL"} and receipt.bound_legacy_order_id == str(order_id) and receipt.bound_order_group_id is None,
                    "EXPOSURE_DISPATCH_CONFLICT", "Risk has not committed this exact legacy order.")
            await session.execute("""UPDATE order_exposure_dispatch SET phase='SENDING',version=version+1,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND order_id=:order""", params)

    async def finish(self, target, order_id, *, acknowledged):
        require(type(acknowledged) is bool, "EXPOSURE_DISPATCH_INVALID", "Explicit transport outcome required.")
        params = {"key": account_key(target), "order": order_id}
        phase = "ACKNOWLEDGED" if acknowledged else "UNKNOWN"
        async with self.sessions() as session:
            await lock_account(session, target)
            current = self._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order", params))
            if current["phase"] == phase: return
            require(current["phase"] == "SENDING", "EXPOSURE_DISPATCH_CONFLICT", "Dispatch outcome cannot overwrite a prior observation.")
            await session.execute("""UPDATE order_exposure_dispatch SET phase=:phase,version=version+1,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND order_id=:order""", {**params, "phase": phase})
            notify_committed(session, 'orders.cash.command', params['key'])


class LegacyExposureAdmission:
    def __init__(self, repository, *, planner: ExposurePlanPort, risk, guard, clock=None):
        self.repository, self.planner, self.risk, self.guard = repository, planner, risk, guard
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _require_current_estimate(self, request):
        now = self.clock()
        require(now.tzinfo is not None and utc_datetime(request.claim.estimation_as_of) <= now < utc_datetime(request.claim.expires_at),
                "EXPOSURE_ESTIMATE_EXPIRED", "A committed reservation does not extend the estimate's validity.")

    async def revise_unsent(self, order, submission, *, command_id, expected_version):
        from .exposure_adjustment import revise_unsent
        return await revise_unsent(self, order, submission, command_id=command_id, expected_version=expected_version)

    async def dispatch(self, order, submission, send, *, modification=False):
        request = await self.planner.plan(order, submission, modification=modification)
        if request is None:
            require(not await self.repository.has_order(order.id), "EXPOSURE_DISPATCH_UNRESOLVED",
                    "A previously admitted order cannot bypass admission after a policy change.")
            return await send()
        require(not modification, "EXPOSURE_MODIFICATION_REQUIRES_RECONCILIATION",
                "Coordinated modifications need a verified replacement and exposure adjustment.")
        request = ExposureReserve.model_validate(request.model_dump(mode="json"))
        require(request.claim.owner_domain in {"LEGACY", "MANUAL"} and
                (request.claim.opening_or_reducing == "OPENING" or request.claim.reduction_ref is not None),
                "EXPOSURE_REDUCTION_REQUIRES_OWNERSHIP", "Owned reductions and option groups require their dedicated proof paths.")
        effect = submission.position_effect.value if isinstance(submission.position_effect, Enum) else submission.position_effect
        require((request.claim.opening_or_reducing == "OPENING" and not submission.reduce_only and effect not in {"CLOSE", "REDUCE", "REVERSE"})
                or (request.claim.opening_or_reducing == "REDUCING" and effect == "CLOSE" and request.claim.reduction_ref is not None),
                "EXPOSURE_REDUCTION_REQUIRES_OWNERSHIP", "A caller's closing flag does not prove owned quantities.")
        asset = {"STK": "US_EQUITY", "FUT": "FUTURE", "CRYPTO_SPOT": "CRYPTO_SPOT",
                 "CRYPTO_PERPETUAL": "CRYPTO_PERPETUAL"}.get(submission.sec_type)
        quantity = decimal_value(submission.quantity_decimal if asset in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"} and submission.quantity_decimal is not None else str(submission.quantity))
        side = submission.side.value if isinstance(submission.side, Enum) else submission.side
        require(asset is not None and side in {"BUY", "SELL"} and quantity > 0 and len(request.claim.contract_deltas) == 1 and
                request.claim.contract_deltas[0].asset_class == asset and
                decimal_value(request.claim.contract_deltas[0].signed_quantity) == (quantity if side == "BUY" else -quantity),
                "EXPOSURE_ESTIMATE_INVALID", "Estimate must match the actual asset and signed order quantity.")
        require(request.order_payload_hash == submission_hash(submission), "CONTENT_HASH_CONFLICT", "Estimate belongs to another order payload.")
        target = request.claim.execution_target
        require(submission.account in {None, "", target.account_id}, "EXECUTION_TARGET_CHANGED", "Order overrides the admitted account.")
        require(self.risk is not None and self.guard is not None, "EXPOSURE_ADMISSION_UNAVAILABLE", "Risk and generation guard are required.")
        await self.guard.guard(target)
        state = await self.repository.prepare(order.id, request)
        require(state["phase"] in {"PREPARED", "RESERVED"}, "EXPOSURE_DISPATCH_UNRESOLVED", "The previous submission is awaiting a broker callback.")
        if state["phase"] == "PREPARED":
            receipt = await self.risk.reserve(request)
            state = await self.repository.record_reservation(target, order.id, receipt)
        # The command ID is stable across lost responses and process restarts.
        claim = ExposureCommit(context=target, command_id="claim-" + digest([request.claim.command_id, order.id]),
            order_id=str(order.id), order_payload_hash=request.order_payload_hash, expected_version=state["receipt"].resource_version)
        claimed = await self.risk.claim(state["reservation_id"], claim)
        # A historical successful claim is not a fresh dispatch decision. Each
        # attempt independently rechecks Account readiness and the current halt.
        current = await self.risk.claim(state["reservation_id"], ExposureCommit(context=target,
            command_id="dispatch-check-" + str(uuid4()), order_id=str(order.id),
            order_payload_hash=request.order_payload_hash, expected_version=claimed.resource_version))
        await self.guard.guard(target)
        self._require_current_estimate(request)
        require(request.order_payload_hash == submission_hash(submission), "CONTENT_HASH_CONFLICT", "Order changed during admission.")
        await self.repository.begin_send(target, order.id, current)
        try:
            self._require_current_estimate(request)
            require(request.order_payload_hash == submission_hash(submission), "CONTENT_HASH_CONFLICT", "Order changed while waiting for the send boundary.")
            intent = ExposureSendIntent(context=target, order_id=order.id, command_id=request.claim.command_id,
                reservation_id=current.reservation_id, reservation_version=current.resource_version,
                order_payload_hash=request.order_payload_hash, claim_hash=current.claim_hash,
                account_checkpoint=current.account_checkpoint, expires_at=request.claim.expires_at)
            result = await send(intent)
        except BaseException as exc:
            # Never release committed financial authority on a transport error.
            # If recording also fails, durable SENDING still blocks all retries.
            try:
                await self.repository.finish(target, order.id, acknowledged=False)
            except Exception:
                LOGGER.exception("Could not persist unresolved exposure dispatch for order %s", order.id)
            if isinstance(exc, Exception):
                raise OptionDomainError("EXPOSURE_DISPATCH_UNRESOLVED", "The original order is awaiting a broker callback.", status=503) from exc
            raise
        try:
            await self.repository.finish(target, order.id, acknowledged=True)
        except Exception as exc:
            raise OptionDomainError("EXPOSURE_DISPATCH_UNRESOLVED", "Broker acknowledgement could not be persisted.", status=503) from exc
        return result
