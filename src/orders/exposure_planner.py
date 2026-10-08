"""Build legacy cash admission from server policy, qualification and Account HTTP."""

from datetime import datetime, timezone
from enum import Enum
from typing import Protocol

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.cash_exposure import CashAdmissionPolicy, CashInstrumentEvidence, CashOrderInput, estimate_cash_order
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.exposure import AccountExposureClaim, ExposureReserve
from ati_shared_sdk.common.options.models import ExecutionTarget

from .exposure_dispatch import _wire, submission_hash


class CashPolicyPort(Protocol):
    async def resolve(self, order, submission) -> CashAdmissionPolicy: ...


class CashInstrumentPort(Protocol):
    async def qualify(self, target: ExecutionTarget, submission) -> CashInstrumentEvidence: ...


def _value(value):
    return value.value if isinstance(value, Enum) else value


class CashExposurePlanner:
    """Only an authenticated policy may opt an account out of coordination.

    Policy activation and native qualification remain owned by their providers.
    Neither browser metadata nor the existence of an adapter can enable them.
    """
    def __init__(self, repository, *, policies: CashPolicyPort, instruments: CashInstrumentPort, account, clock=None):
        self.repository, self.policies, self.instruments, self.account = repository, policies, instruments, account
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _policy_current(self, policy):
        now = self.clock()
        require(now.tzinfo is not None and utc_datetime(policy.as_of) <= now < utc_datetime(policy.expires_at),
                "EXPOSURE_POLICY_UNAVAILABLE", "Account policy is stale or dated in the future.")

    async def plan(self, order, submission, *, modification=False):
        return await self._plan(order, submission, modification=modification)

    async def replacement(self, order, submission):
        return await self._plan(order, submission, replacement=True)

    async def _plan(self, order, submission, *, modification=False, replacement=False):
        require(self.policies is not None, "EXPOSURE_POLICY_UNAVAILABLE", "Authenticated account policy is required.")
        value = await self.policies.resolve(order, submission)
        require(value is not None, "EXPOSURE_POLICY_UNAVAILABLE", "Missing policy is not a disabled account.")
        policy = CashAdmissionPolicy.model_validate(value.model_dump(mode="json"))
        self._policy_current(policy)
        target = policy.context
        require(submission.account in {None, "", target.account_id}, "EXECUTION_TARGET_CHANGED", "Per-order account differs from policy.")
        from .delivery_close import DeliveryCloseRepository
        deliveries = DeliveryCloseRepository(self.repository)
        delivery = await deliveries.command(target, submission.command_id)
        if not policy.enabled:
            require(delivery is None, 'EXPOSURE_ADMISSION_UNAVAILABLE', 'Delivery exits cannot opt out of shared admission.')
            require(not await self.repository.has_order(order.id), "EXPOSURE_DISPATCH_UNRESOLVED", "Retained admission prevents opting this order out.")
            return None
        require(not modification, "EXPOSURE_MODIFICATION_REQUIRES_RECONCILIATION", "Native replacement requires its own reconciliation.")
        payload_hash = submission_hash(submission)
        previous = await self.repository.get(target, order.id)
        if previous is not None and not replacement:
            require(previous["request"].claim.execution_target == target and previous["order_payload_hash"] == payload_hash,
                    "CONTENT_HASH_CONFLICT", "Order is already bound to its original admission.")
            require(previous.get("estimate") is not None, "EXPOSURE_ESTIMATE_UNAVAILABLE", "Cash admission requires retained estimation evidence.")
            # Fee changes and fresh observations cannot replace a retained plan
            # after a lost reply. Dispatch still checks current readiness/expiry.
            return previous["request"]
        require(self.instruments is not None and self.account is not None, "EXPOSURE_ESTIMATE_UNAVAILABLE", "Qualification and Account evidence are required.")
        instrument = await self.instruments.qualify(target, submission)
        instrument = CashInstrumentEvidence.model_validate(instrument.model_dump(mode="json"))
        asset = {"STK": "US_EQUITY", "FUT": "FUTURE", "OPT": "US_OPTION", "CRYPTO_SPOT": "CRYPTO_SPOT",
                 "CRYPTO_PERPETUAL": "CRYPTO_PERPETUAL"}.get(submission.sec_type)
        require(asset is not None, "EXPOSURE_ESTIMATE_UNAVAILABLE", "Unsupported asset class.")
        quantity = (submission.quantity_decimal if asset in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"} and submission.quantity_decimal is not None
                    else _wire(submission.quantity))
        price = None if submission.limit_price is None else _wire(submission.limit_price)
        if submission.limit_price_decimal is not None:
            require(price is not None and decimal_value(submission.limit_price_decimal) == decimal_value(str(price)),
                    "EXPOSURE_ESTIMATE_INVALID", "Decimal and actual broker limit prices differ.")
        inputs = CashOrderInput(context=target, order_payload_hash=payload_hash, instrument_id=instrument.instrument_id,
            symbol=submission.symbol, asset_class=asset, side=_value(submission.side), quantity=str(quantity),
            order_type=_value(submission.order_type), limit_price=None if price is None else str(price), currency=submission.currency,
            reduce_only=submission.reduce_only, position_effect=_value(submission.position_effect))
        estimate = estimate_cash_order(inputs, instrument, policy.fees, now=self.clock(), delivery_close=delivery is not None)
        value = await self.account.snapshot(target, refresh=False)
        account = AccountEvidenceSnapshot.model_validate(value.model_dump(mode="json"))
        require(account.observation.execution_target == target, "EXECUTION_TARGET_CHANGED", "Account returned another context.")
        account.require_fresh(self.clock())
        require(delivery is not None or account.complete, "ACCOUNT_RECONCILIATION_REQUIRED", "Account cannot support new exposure.")
        self._policy_current(policy)
        require(payload_hash == submission_hash(submission), "CONTENT_HASH_CONFLICT", "Submission changed while planning.")
        # Recheck expiry after the Account request without generating a new
        # estimate timestamp. Identical inputs always produce the same plan.
        estimate = estimate_cash_order(inputs, instrument, policy.fees, now=self.clock(), delivery_close=delivery is not None)
        owner_domain = "MANUAL" if _value(submission.order_source) == "manual" else "LEGACY"
        owner = str(submission.metrics_owner_id or submission.strategy or order.id)
        reduction = None
        if delivery is not None:
            from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery
            from ati_shared_sdk.common.options.delivery_close import require_delivery_account
            reduction = await deliveries.prepare(target, order, submission, instrument, payload_hash)
            proof = await deliveries.proof(CashReductionQuery(context=target, reduction_ref=reduction.reduction_ref))
            require_delivery_account(account, proof, now=self.clock())
            owner_domain, owner = reduction.owner_domain, reduction.owner_id
        elif estimate.estimation_source == "cash-owned-close-v1":
            from .cash_reduction import CashReductionRepository
            reduction = await CashReductionRepository(self.repository).prepare(target, order, submission,
                instrument, owner_domain, owner, payload_hash)
        request = ExposureReserve(account_checkpoint=account.checkpoint, order_payload_hash=payload_hash,
            claim=AccountExposureClaim(execution_target=target, owner_domain=owner_domain, owner_id=owner,
                command_id="legacy-admission-" + digest([account_key(target), order.id]), opening_or_reducing="REDUCING" if reduction else "OPENING",
                required_cash=estimate.required_cash, required_buying_power=estimate.required_buying_power,
                incremental_max_loss_cash=estimate.incremental_max_loss_cash,
                contract_deltas=[dict(instrument_id=instrument.instrument_id, asset_class=asset,
                    signed_quantity=decimal_string(decimal_value(str(quantity)) * (-1 if _value(submission.side) == 'SELL' else 1)))],
                estimation_source=estimate.estimation_source, estimation_as_of=estimate.estimation_as_of,
                expires_at=utc_string(min(utc_datetime(estimate.expires_at), utc_datetime(policy.expires_at))),
                broker_snapshot_id=account.observation.snapshot_id, reduction_ref=reduction.reduction_ref if reduction else None))
        if replacement:
            require(previous is not None and previous["phase"] in {"PREPARED", "RESERVED"}
                    and estimate.estimation_source == "cash-limit-v1", "EXPOSURE_ADJUSTMENT_FORBIDDEN",
                    "Only an unsent supported cash opening can be revised.")
            return request, estimate, policy
        state = await self.repository.prepare(order.id, request, estimation_evidence=estimate,
            policy_evidence=policy.model_dump(mode="json"))
        return state["request"]
