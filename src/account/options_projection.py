"""Account's exact broker evidence projection over the scoped Runner client."""

from contextlib import nullcontext
from pydantic import ValidationError
from algo_trader_broker_sdk import dataclass_to_payload

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.options import ActivityQuery, OptionScope
from ati_shared_sdk.common.options.account_evidence import (
    AccountFeeEvidence, CashExecutionEvidence, StockInventoryEvidence, BrokerAccountObservation, BrokerPositionEvidence, LifecycleEvidence, OptionAccountCapabilities,
    UnresolvedPositionEvidence, account_key, normalize_position_cost,
)
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import CanonicalContract, ExecutionTarget
from ati_shared_sdk.common.options.order_events import native_order_reference


def lifecycle_evidence(items):
    return [LifecycleEvidence(source=item.source, activity_id=item.event_id, revision=item.revision, kind=item.kind,
        contract_id=item.canonical_id, signed_option_contracts_delta=item.signed_option_contracts_delta,
        underlying=item.underlying, delivered_shares=item.delivered_shares, cash_delta=item.cash_delta,
        currency=item.currency, effective_at=item.effective_at, correction_of_revision=item.correction_of_revision,
        raw_ref=item.raw_ref, effective_date=item.effective_date) for item in items]


class RunnerAccountEvidence:
    def __init__(self, client: BrokerRunnerClient):
        self.client = client

    async def current_target(self):
        return await self.client.current_option_context()

    @staticmethod
    def scope(target: ExecutionTarget) -> OptionScope:
        return OptionScope("options/1.0", account_key(target), target.profile_id, target.expected_generation,
                           target.account_id, target.environment.lower())

    async def guard_target(self, target: ExecutionTarget):
        await self.client.guard_option_context(self.scope(target))

    async def import_flex_statement(self, request):
        return await self.client.import_option_flex_statement(request)

    async def option_lifecycle_activity(self, target):
        cursor, events = None, []
        scope = dataclass_to_payload(self.scope(target))
        for _ in range(16):
            page = await self.client.option_lifecycle_events(ActivityQuery(**scope, since=None, cursor=cursor, limit=200))
            events.extend(lifecycle_evidence(page.events))
            if not page.next_cursor:
                return events, bool(set(page.unresolved_refs) & {'IB_FLEX_PENDING', 'IB_FLEX_UNAVAILABLE'})
            require(page.next_cursor != cursor, 'LIFECYCLE_CURSOR_INVALID', 'Broker activity cursor repeated.')
            cursor = page.next_cursor
        raise OptionDomainError('LIFECYCLE_ACTIVITY_LIMIT', 'Broker option activity exceeded the bounded collection.')

    async def option_account_capabilities(self, target: ExecutionTarget) -> OptionAccountCapabilities:
        result = await self.client.option_account_permissions(self.scope(target))
        require(result.scope == self.scope(target), "EXECUTION_TARGET_CHANGED", "Account permission scope changed.")
        return OptionAccountCapabilities(execution_target=target, approval_status=result.approval_status,
            approval_level=result.approval_level, permitted_structures=list(result.permitted_structures),
            trading_entitlement=result.trading_entitlement, data_entitlement=result.data_entitlement,
            lifecycle_support=result.lifecycle_support, bp_semantics=result.bp_semantics,
            snapshot_at=result.observed_at, valid_until=result.expires_at, source_ref=result.source_ref,
            readiness_reasons=list(result.reason_codes), approval_authority=result.approval_authority,
            trading_authority=result.trading_authority,
            advisory_reasons=list(result.advisory_reason_codes) if result.advisory_reason_codes is not None else None)

    async def option_account_observation(self, target: ExecutionTarget) -> BrokerAccountObservation:
        from ati_shared_sdk.common.broker.option_catalog_lock import option_catalog_lock
        # Wait before collecting financial facts. Concurrent qualification may
        # legitimately take longer than five seconds; the evidence's separate
        # five-second age limit still starts at its original native capture.
        # Alpaca reads retain immutable contract identities and verify the
        # connection again at completion. Its activity HTTP capture must not
        # hold up independent quote reads behind the shared IBKR catalog lock.
        coordination = (nullcontext() if target.broker == "ALPACA" else
            option_catalog_lock(account_key(target), target.profile_id, target.expected_generation, wait_seconds=30))
        async with coordination:
            recovery = await self.client.option_recovery_context(self.scope(target))
            result = await self.client.option_account_state(self.scope(target))
        require(result.scope == self.scope(target), "EXECUTION_TARGET_CHANGED", "Account observation scope changed.")
        require(all(item.provider_id == target.broker for item in result.cash_executions or ()) and
                (result.stock_inventory is None or result.stock_inventory.provider_id == target.broker),
                "ACCOUNT_SOURCE_IDENTITY_MISMATCH", "Normalized native facts need the verified connection provider identity.")
        positions, unresolved = [], [UnresolvedPositionEvidence.model_validate(dataclass_to_payload(item)) for item in result.unresolved_positions]
        reasons = set(result.quality_reasons)
        for item in result.positions:
            economic = {"contract_id": item.contract.canonical_id, **dataclass_to_payload(item.contract.key)}
            try:
                contract = CanonicalContract.model_validate(economic)
            except (OptionDomainError, ValidationError):
                # Keep evidence for adjusted, external or unsupported contracts;
                # do not drop their quantity or guess a standard deliverable.
                unresolved.append(UnresolvedPositionEvidence(broker_position_ref=item.broker_position_ref,
                    provider_contract_id=item.binding.broker_contract_id, asset_type="OPTION", signed_quantity=str(item.signed_contracts),
                    raw_ref=item.raw_ref, raw_payload_hash=item.raw_payload_hash,
                    reason_codes=["UNSUPPORTED_CONTRACT_IDENTITY"]))
                continue
            total, average = normalize_position_cost(item.raw_cost_value, unit=item.raw_cost_unit,
                signed_contracts=item.signed_contracts, multiplier=contract.multiplier)
            deliverable = {key: economic[key] for key in ("underlying", "currency", "multiplier", "settlement", "deliverable_id")}
            positions.append(BrokerPositionEvidence(contract=contract,
                broker_binding_id=digest(dataclass_to_payload(item.binding)), broker_position_ref=item.broker_position_ref,
                signed_contracts=item.signed_contracts, cost_basis_cash=total,
                cost_basis_unit="CASH_TOTAL" if total is not None else "UNKNOWN", average_premium_per_unit=average,
                deliverable_hash=digest(deliverable), raw_cost_ref=item.raw_ref,
                broker_as_of=item.broker_as_of, received_at=item.received_at))
        lifecycle = lifecycle_evidence(result.activities)
        return BrokerAccountObservation(execution_target=target, recovery_context=None if recovery is None else recovery.current,
            snapshot_id=result.snapshot_id, position_cost_required=False,
            as_of=result.observed_at, received_at=result.received_at, currency=result.currency,
            equity_cash=result.equity_cash, cash_available=result.cash_available, option_buying_power=result.option_buying_power,
            raw_broker_buying_power={item.name: item.value for item in result.raw_buying_power}, bp_semantics=result.bp_semantics,
            source_checkpoint=result.source_checkpoint, positions=positions, unresolved_positions=unresolved,
            open_order_refs=[native_order_reference(target, item.broker_order_session_key, item.broker_order_id)
                for item in result.open_order_refs], unowned_order_refs=[], lifecycle_events=lifecycle,
            positions_complete=result.positions_complete, orders_complete=result.orders_complete,
            executions_complete=result.executions_complete, lifecycle_complete=result.lifecycle_complete,
            quality_reasons=sorted(reasons),
            advisory_quality_reasons=list(result.advisory_quality_reasons) if result.advisory_quality_reasons is not None else None, fees=[AccountFeeEvidence.model_validate(dataclass_to_payload(item)) for item in result.fees],
            fees_complete=result.fees_complete, fee_quality_reasons=list(result.fee_quality_reasons),
            cash_executions=[CashExecutionEvidence.model_validate(dataclass_to_payload(item)) for item in result.cash_executions or ()],
            stock_inventory=None if result.stock_inventory is None else StockInventoryEvidence.model_validate(dataclass_to_payload(result.stock_inventory)))
