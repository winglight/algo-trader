"""Orders-only shared account admission. Account reads precede account locking."""

from typing import Mapping, Protocol
from datetime import timedelta

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exposure import AccountExposureClaim, ExposureCommit, ExposureRelease, ExposureReserve, ExposureReflect
from ati_shared_sdk.common.options.models import ExecutionTarget, Reservation
from ati_shared_sdk.common.options.canonical import decimal_value, utc_datetime, strict_json_loads
from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery, CashReductionEvidence
from ati_shared_sdk.common.options.delivery_close import DeliveryReductionEvidence, require_delivery_account
from ati_shared_sdk.common.options.stock_control import StockTerminalQuery, StockTerminalEvidence, StockReflectionEvidence

from .exposure_repository import AccountScope, ExposureRepository, ExposureRequest


class AccountEvidencePort(Protocol):
    async def snapshot(self, target: ExecutionTarget, *, refresh: bool = False) -> AccountEvidenceSnapshot: ...


class ExposureService:
    def __init__(self, repository: ExposureRepository, *, account: AccountEvidencePort | None,
                 certified_sources: Mapping[str, frozenset[str]]):
        self.repository, self.account = repository, account
        # Server-owned certification, never copied from a request or enabled by
        # the presence of a generic adapter. Empty means no certified estimator.
        self.certified_sources = {key: frozenset(assets) for key, assets in certified_sources.items()}
        self.admission_policies = None
        self.terminal_orders = None

    @staticmethod
    def scope(target):
        return AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)

    def certify(self, claim):
        require(claim.owner_domain in {"LEGACY", "MANUAL"}, "OPTIONS_PREPARATION_REQUIRED",
                "Option entries use the atomic reservation and Guardian preparation path.")
        require(claim.opening_or_reducing == "OPENING" or
                (claim.estimation_source in {"cash-owned-close-v1", "delivery-owned-close-v1"} and claim.reduction_ref is not None), "EXPOSURE_REDUCTION_REQUIRES_OWNERSHIP",
                "A reduction requires verified owned quantities and closing allocation.")
        source = "cash-limit-v1" if claim.estimation_source in {"cash-owned-close-v1", "delivery-owned-close-v1"} else claim.estimation_source
        allowed = self.certified_sources.get(source, frozenset())
        if source == "cash-limit-v1" and "US_EQUITY" not in allowed and self.admission_policies is not None:
            # Owned exits are independently proved below and add no risk.
            # Revoking an opening policy must not prevent that reduction.
            if claim.opening_or_reducing == "OPENING":
                try:
                    self.admission_policies.resolve(claim.execution_target, self.repository.clock())
                except OptionDomainError as exc:
                    if exc.code != 'ADMISSION_POLICY_UNAVAILABLE':
                        raise
                    # Settings are monetary authority, not estimator certification.
                    # Report the actual missing capability instead of asking for
                    # a duplicate environment-level account amount policy.
                else:
                    allowed = allowed | {"US_EQUITY"}
            else:
                allowed = allowed | {"US_EQUITY"}
        require(all(delta.asset_class in allowed for delta in claim.contract_deltas),
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "No certified estimator covers these assets.")

    async def reduction(self, claim, payload_hash, order_id=None):
        if claim.opening_or_reducing != "REDUCING":
            return None
        require(self.terminal_orders is not None, "CASH_OWNERSHIP_UNAVAILABLE", "Risk needs independently authenticated closing allocations.")
        query = CashReductionQuery(context=claim.execution_target, reduction_ref=claim.reduction_ref)
        delivery = claim.estimation_source == 'delivery-owned-close-v1'
        proof = (DeliveryReductionEvidence.model_validate((await self.terminal_orders.delivery_reduction(query)).model_dump(mode='json'))
                 if delivery else CashReductionEvidence.model_validate((await self.terminal_orders.cash_reduction(query)).model_dump(mode="json")))
        allocation = proof.allocation
        require(proof.query == query and allocation.order_payload_hash == payload_hash
                and (order_id is None or str(allocation.order_id) == str(order_id))
                and (allocation.owner_domain, allocation.owner_id) == (claim.owner_domain, claim.owner_id)
                and len(claim.contract_deltas) == 1 and claim.contract_deltas[0].asset_class == "US_EQUITY"
                and claim.contract_deltas[0].instrument_id == allocation.instrument_id
                and decimal_value(claim.contract_deltas[0].signed_quantity) == (allocation.signed_quantity if delivery else -allocation.quantity)
                and decimal_value(claim.incremental_max_loss_cash) == 0,
                "CASH_OWNERSHIP_INVALID", "Reduction must match its reserved original executions and complete closing order.")
        return proof

    async def proof(self, target, reduction=None):
        require(self.account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Risk needs independently authenticated Account evidence.")
        value = await self.account.snapshot(target, refresh=False)
        checked = AccountEvidenceSnapshot.model_validate(value.model_dump(mode="json"))
        require(account_key(checked.observation.execution_target) == account_key(target), "ACCOUNT_EVIDENCE_MISMATCH", "Financial evidence belongs to another ledger.")
        checked.require_fresh(self.repository.clock())
        if isinstance(reduction, DeliveryReductionEvidence):
            require_delivery_account(checked, reduction, now=self.repository.clock())
        else:
            require(checked.complete, "ACCOUNT_RECONCILIATION_REQUIRED", "Account contains unresolved exposure or permissions.")
        return checked

    @staticmethod
    def wire(row, target):
        require(row.get("source_claim") is not None, "EXPOSURE_CLAIM_EVIDENCE_REQUIRED", "Legacy internal claim has no public source evidence.")
        keys = ("reservation_id", "owner_domain", "owner_id", "command_id", "claim_hash", "status", "held_bp_cash",
                "held_risk_cash", "remaining_bp_cash", "bound_order_group_id", "bound_legacy_order_id",
                "account_checkpoint", "created_at", "expires_at", "resource_version")
        source=AccountExposureClaim.model_validate(strict_json_loads(row['source_claim'])) if isinstance(row['source_claim'],str) else AccountExposureClaim.model_validate(row['source_claim'])
        require(account_key(source.execution_target)==account_key(target), 'EXPOSURE_CLAIM_CONFLICT',
                'Reservation evidence belongs to another financial ledger.')
        # A retained reservation is a local financial fact. Return its original
        # evidence identity; never hide or relabel it after a reconnect.
        return Reservation.model_validate({**{key: row[key] for key in keys}, "execution_target": source.execution_target.model_dump(mode="json")}).model_dump(mode="json")

    async def get(self, reservation_id, target):
        row = await self.repository.get(self.scope(target), reservation_id)
        if row is None:
            raise OptionDomainError("RESERVATION_NOT_FOUND", "Reservation is not in this account.", status=404)
        return self.wire(row, target)

    async def reserve(self, request: ExposureReserve):
        request = ExposureReserve.model_validate(request.model_dump(mode="json"))
        claim, body = request.claim, request.model_dump(mode="json")
        target = claim.execution_target
        scope = self.scope(target)
        previous = await self.repository.command_receipt(scope, claim.command_id, "RESERVE", body)
        if previous is not None:
            return previous
        self.certify(claim)
        reduction = await self.reduction(claim, request.order_payload_hash)
        evidence = await self.proof(target, reduction)
        require(request.account_checkpoint == evidence.checkpoint and claim.broker_snapshot_id == evidence.observation.snapshot_id,
                "ACCOUNT_CHECKPOINT_CHANGED", "Claim requires the latest Account checkpoint.")
        internal = ExposureRequest(account=scope, profile_id=target.profile_id, expected_generation=target.expected_generation,
            command_id=claim.command_id, owner_domain=claim.owner_domain, owner_id=claim.owner_id,
            order_payload_hash=request.order_payload_hash, required_bp_cash=claim.required_buying_power,
            required_cash=claim.required_cash, incremental_risk_cash=claim.incremental_max_loss_cash,
            estimation_source=claim.estimation_source, snapshot_id=claim.broker_snapshot_id,
            account_checkpoint=request.account_checkpoint, source_claim=claim)
        async def execute(repo):
            await repo.verify_account_evidence(evidence, reducing=reduction is not None, delivery_evidence=reduction)
            return self.wire(await repo.reserve(internal, reduction_evidence=reduction), target)
        return await self.repository.public_command(scope, claim.command_id, "RESERVE", body, execute)

    async def adjust(self, reservation_id, request):
        from ati_shared_sdk.common.options.exposure import ExposureAdjust
        request = ExposureAdjust.model_validate(request.model_dump(mode="json"))
        target, replacement = request.context, request.replacement
        scope, claim = self.scope(target), replacement.claim
        body = {"reservation_id": reservation_id, **request.model_dump(mode="json")}
        prior = await self.repository.command_receipt(scope, request.command_id, "ADJUST", body)
        if prior is not None:
            return prior
        self.certify(claim)
        evidence = await self.proof(target)
        require(replacement.account_checkpoint == evidence.checkpoint and claim.broker_snapshot_id == evidence.observation.snapshot_id,
                "ACCOUNT_CHECKPOINT_CHANGED", "Adjustment requires current independent Account evidence.")
        internal = ExposureRequest(account=scope, profile_id=target.profile_id, expected_generation=target.expected_generation,
            command_id=claim.command_id, owner_domain=claim.owner_domain, owner_id=claim.owner_id,
            order_payload_hash=replacement.order_payload_hash, required_bp_cash=claim.required_buying_power,
            required_cash=claim.required_cash, incremental_risk_cash=claim.incremental_max_loss_cash,
            estimation_source=claim.estimation_source, snapshot_id=claim.broker_snapshot_id,
            account_checkpoint=replacement.account_checkpoint, source_claim=claim)
        async def execute(repo):
            await repo.verify_account_evidence(evidence)
            return self.wire(await repo.adjust_held(reservation_id, internal,
                expected_version=request.expected_version, previous_claim_hash=request.previous_claim_hash), target)
        return await self.repository.public_command(scope, request.command_id, "ADJUST", body, execute)

    async def claim(self, reservation_id, request: ExposureCommit):
        request = ExposureCommit.model_validate(request.model_dump(mode="json"))
        scope, target = self.scope(request.context), request.context
        body = {"reservation_id": reservation_id, **request.model_dump(mode="json")}
        previous = await self.repository.command_receipt(scope, request.command_id, "CLAIM", body)
        if previous is not None:
            return previous
        row = await self.repository.get(scope, reservation_id)
        if row is None:
            raise OptionDomainError("RESERVATION_NOT_FOUND", "Reservation is not in this account.", status=404)
        self.wire(row, target)
        self.certify(AccountExposureClaim.model_validate(row["source_claim"]))
        reduction = await self.reduction(AccountExposureClaim.model_validate(row["source_claim"]), request.order_payload_hash, request.order_id)
        evidence = await self.proof(target, reduction)
        async def execute(repo):
            await repo.verify_account_evidence(evidence, reducing=reduction is not None, delivery_evidence=reduction)
            claimed = await repo.claim(scope, reservation_id, expected_version=request.expected_version,
                order_id=request.order_id, order_payload_hash=request.order_payload_hash,
                profile_id=target.profile_id, generation=target.expected_generation, reduction_evidence=reduction)
            require(claimed["account_checkpoint"] == evidence.checkpoint, "ACCOUNT_CHECKPOINT_CHANGED",
                    "A fresh claim command cannot authorize dispatch against a changed Account checkpoint.")
            return self.wire(claimed, target)
        return await self.repository.public_command(scope, request.command_id, "CLAIM", body, execute)

    async def release(self, reservation_id, request: ExposureRelease):
        request = ExposureRelease.model_validate(request.model_dump(mode="json"))
        scope, target = self.scope(request.context), request.context
        body = {"reservation_id": reservation_id, **request.model_dump(mode="json")}
        previous = await self.repository.command_receipt(scope, request.command_id, "RELEASE", body)
        if previous is not None:
            return previous
        stored = await self.repository.get(scope, reservation_id)
        if stored is None:
            raise OptionDomainError("RESERVATION_NOT_FOUND", "Reservation is not in this account.", status=404)
        self.wire(stored, target)
        terminal = None
        if request.reason == "OWNED_CASH_FLAT":
            from .cash_flat import release_flat
            return await release_flat(self, stored, reservation_id, request, body)
        if stored["status"] in {"COMMITTED", "REFLECTED"}:
            require(self.terminal_orders is not None and request.orders_evidence_ref is not None
                    and stored["bound_legacy_order_id"] is not None, "EXPOSURE_UNRESOLVED",
                    "Committed exposure needs independently verified Orders terminal evidence.")
            query = StockTerminalQuery(context=target, order_id=int(stored["bound_legacy_order_id"]),
                reservation_id=reservation_id, evidence_ref=request.orders_evidence_ref)
            terminal = StockTerminalEvidence.model_validate((await self.terminal_orders.exposure_terminal(query)).model_dump(mode="json"))
            require(terminal.query == query and terminal.order_payload_hash == stored["order_payload_hash"],
                    "EXPOSURE_TERMINAL_INVALID", "Orders terminal proof differs from the committed order.")
        async def execute(repo):
            row = await repo.get(scope, reservation_id)
            if row is None:
                raise OptionDomainError("RESERVATION_NOT_FOUND", "Reservation is not in this account.", status=404)
            self.wire(row, target)
            require(row["status"] in {"HELD", "RELEASED", "EXPIRED"} or terminal is not None, "EXPOSURE_UNRESOLVED",
                    "Committed exposure needs independently verified Orders terminal evidence.")
            if terminal is not None:
                checked = utc_datetime(terminal.checked_at)
                require(checked <= repo.clock() < checked + timedelta(seconds=2),
                        "EXPOSURE_TERMINAL_EXPIRED", "Orders terminal proof expired before release.")
                require(row["bound_legacy_order_id"] == str(terminal.query.order_id)
                        and row["order_payload_hash"] == terminal.order_payload_hash,
                        "EXPOSURE_TERMINAL_INVALID", "Reservation binding changed during reconciliation.")
            return self.wire(await repo.release(scope, reservation_id, expected_version=request.expected_version,
                confirmed_no_exposure=terminal is not None,
                orders_evidence_ref=terminal.query.evidence_ref if terminal else None,
                terminal_evidence=terminal.model_dump(mode="json") if terminal else None), target)
        return await self.repository.public_command(scope, request.command_id, "RELEASE", body, execute)

    async def reflect(self, reservation_id, request: ExposureReflect):
        request = ExposureReflect.model_validate(request.model_dump(mode="json"))
        target, scope = request.context, self.scope(request.context)
        body = dict(reservation_id=reservation_id, **request.model_dump(mode="json"))
        previous = await self.repository.command_receipt(scope, request.command_id, "REFLECT", body)
        if previous is not None:
            return previous
        stored = await self.repository.get(scope, reservation_id)
        require(stored is not None, "RESERVATION_NOT_FOUND", "Reservation is not in this account.")
        self.wire(stored, target)
        require(stored["status"] in {"COMMITTED", "REFLECTED"} and stored["bound_legacy_order_id"] is not None
                and self.terminal_orders is not None and self.account is not None,
                "EXPOSURE_UNRESOLVED", "Reflection requires Orders and independent Account evidence.")
        query = StockTerminalQuery(context=target, order_id=int(stored["bound_legacy_order_id"]),
            reservation_id=reservation_id, evidence_ref=request.orders_evidence_ref)
        filled = StockReflectionEvidence.model_validate((await self.terminal_orders.exposure_reflection(query)).model_dump(mode="json"))
        require(filled.query == query and filled.order_payload_hash == stored["order_payload_hash"],
                "EXPOSURE_TERMINAL_INVALID", "Orders reflected another admitted order.")
        evidence = AccountEvidenceSnapshot.model_validate((await self.account.snapshot(target, refresh=True)).model_dump(mode="json"))
        require(evidence.observation.execution_target == target, 'EXECUTION_TARGET_CHANGED', 'Reflection Account context changed.')
        delivery = None
        if stored['source_claim']['estimation_source'] == 'delivery-owned-close-v1':
            delivery = await self.reduction(AccountExposureClaim.model_validate(stored['source_claim']), stored['order_payload_hash'], query.order_id)
            require_delivery_account(evidence, delivery, now=self.repository.clock(), inventory=False)
        else:
            require(evidence.complete, "ACCOUNT_RECONCILIATION_REQUIRED", "Reflection requires a complete independent Account checkpoint.")
        require(utc_datetime(evidence.observation.as_of) >= utc_datetime(filled.native_evidence.state.observed_at),
                "ACCOUNT_CHECKPOINT_CHANGED", "Account must observe funds after the native terminal order.")
        filled.require_account_executions(evidence.observation)
        # Account refresh may take time. Revalidate Orders' exact same retained
        # executions before the budget transaction, without trusting caller flags.
        current = StockReflectionEvidence.model_validate((await self.terminal_orders.exposure_reflection(query)).model_dump(mode="json"))
        require(current.query == filled.query and current.fills == filled.fills and current.native_evidence == filled.native_evidence,
                "EXPOSURE_FILLS_INVALID", "Orders financial evidence changed during Account refresh.")
        async def execute(repo):
            require(utc_datetime(current.checked_at) <= repo.clock() < utc_datetime(current.checked_at) + timedelta(seconds=2),
                    "EXPOSURE_TERMINAL_EXPIRED", "Orders reflection proof expired before reconciliation.")
            await repo.refresh_account(evidence)
            result = await repo.mark_reflected(scope, reservation_id, expected_version=request.expected_version,
                account_checkpoint=evidence.checkpoint, evidence_ref=query.evidence_ref,
                reflection_evidence=dict(orders=current.model_dump(mode="json"), account=evidence.model_dump(mode="json")),
                delivery_evidence=delivery)
            return self.wire(result, target)
        return await self.repository.public_command(scope, request.command_id, "REFLECT", body, execute)

    async def authorize_dispatch(self, request):
        stored = await self.repository.get(self.scope(request.context), request.intent.reservation_id)
        require(stored is not None and stored.get("source_claim") is not None,
                "RESERVATION_NOT_FOUND", "Dispatch requires a retained public exposure claim.")
        self.wire(stored, request.context)
        self.certify(AccountExposureClaim.model_validate(stored["source_claim"]))
        reduction = await self.reduction(AccountExposureClaim.model_validate(stored["source_claim"]),
            request.intent.order_payload_hash, request.intent.order_id)
        evidence = await self.proof(request.context, reduction)
        return await self.repository.authorize_dispatch(request, evidence, reduction_evidence=reduction)

