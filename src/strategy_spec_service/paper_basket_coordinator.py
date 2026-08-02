"""Explicitly gated U2D Paper coordinator for deterministic basket execution."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any, Mapping, Protocol, Sequence

from ati_shared_sdk.common.basket_oms import (
    BasketOmsEventV1,
    BasketPortfolioStateV1,
    apply_basket_oms_event,
    create_basket_portfolio_state,
    register_basket_order_intents,
)
from ati_shared_sdk.common.schemas.unified_runtime import UnifiedRuntimeContractError
from ati_shared_sdk.common.schemas.unified_runtime_state import (
    OrderIntentV2,
    StrategyIntentV2,
    project_runtime_exit_order_intent,
)


class PaperBasketSubmitter(Protocol):
    async def submit(self, intent: OrderIntentV2) -> Sequence[BasketOmsEventV1 | Mapping[str, Any]]:
        """Submit/reconcile one stable command and return authoritative lifecycle events."""


class PaperBasketStateStore(Protocol):
    async def load(self, group_key: str) -> BasketPortfolioStateV1 | None: ...

    async def save(self, group_key: str, state: BasketPortfolioStateV1) -> None: ...


def require_paper_basket_canary(*, environment: str, capability_enabled: bool) -> None:
    normalized = str(environment or "").strip().lower()
    if normalized == "live":
        raise UnifiedRuntimeContractError(
            "Live coordinated basket execution remains disabled"
        )
    if normalized != "paper":
        raise UnifiedRuntimeContractError(
            "coordinated basket execution is only available in explicit Paper canary mode"
        )
    if not capability_enabled:
        raise UnifiedRuntimeContractError(
            "Paper coordinated basket capability is disabled by default"
        )


def paper_basket_group_key(strategy: StrategyIntentV2) -> str:
    digest = hashlib.sha256(
        f"{strategy.deployment_id}|{strategy.position_group_id}".encode()
    ).hexdigest()[:24]
    return f"u2basket:{digest}"


class PaperBasketCoordinator:
    """Coordinates non-atomic Paper legs with durable recovery after each event."""

    def __init__(
        self,
        *,
        store: PaperBasketStateStore,
        submitter: PaperBasketSubmitter,
        capability_enabled: bool = False,
    ) -> None:
        self._store = store
        self._submitter = submitter
        self._capability_enabled = capability_enabled

    async def execute(
        self,
        *,
        environment: str,
        state_id: str,
        run_id: str,
        strategy_intent: StrategyIntentV2 | Mapping[str, Any],
        entry_order_intents: Sequence[OrderIntentV2 | Mapping[str, Any]],
    ) -> BasketPortfolioStateV1:
        require_paper_basket_canary(
            environment=environment,
            capability_enabled=self._capability_enabled,
        )
        strategy = (
            strategy_intent
            if isinstance(strategy_intent, StrategyIntentV2)
            else StrategyIntentV2.model_validate(strategy_intent)
        )
        entries = [
            item if isinstance(item, OrderIntentV2) else OrderIntentV2.model_validate(item)
            for item in entry_order_intents
        ]
        if any(intent.reduce_only for intent in entries):
            raise UnifiedRuntimeContractError(
                "Paper basket entry_order_intents must not contain reduce-only orders"
            )
        group_key = paper_basket_group_key(strategy)
        state = await self._store.load(group_key)
        if state is None:
            state = create_basket_portfolio_state(
                state_id=state_id,
                run_id=run_id,
                strategy_intent=strategy,
                order_intents=entries,
            )
            await self._store.save(group_key, state)
        else:
            self._validate_restored_identity(state, strategy, entries)

        if state.status in {"CLOSED", "HALTED", "OPEN"}:
            return state
        if state.status in {"BROKEN_HEDGE", "COMPENSATING"}:
            return await self._recover(group_key, state, entries)

        entry_by_instrument = {intent.instrument_id: intent for intent in entries}
        ordered_entries = [
            entry_by_instrument[target.instrument_id] for target in strategy.targets
        ]
        for intent in ordered_entries:
            leg = next(item for item in state.legs if item.leg_id == intent.leg_id)
            if leg.status in {"FILLED", "REJECTED", "CANCELLED"}:
                continue
            state = await self._submit_and_persist(group_key, state, intent)
            if state.status in {"BROKEN_HEDGE", "HALTED", "FLAT"}:
                break
        if state.status == "BROKEN_HEDGE":
            state = await self._recover(group_key, state, entries)
        return state

    async def _submit_and_persist(
        self,
        group_key: str,
        state: BasketPortfolioStateV1,
        intent: OrderIntentV2,
    ) -> BasketPortfolioStateV1:
        events = list(await self._submitter.submit(intent))
        if not events:
            raise UnifiedRuntimeContractError(
                "Paper basket submitter must return authoritative lifecycle evidence"
            )
        parsed_events = [
            item if isinstance(item, BasketOmsEventV1) else BasketOmsEventV1.model_validate(item)
            for item in events
        ]
        for event in sorted(parsed_events, key=lambda item: (item.available_at, item.event_id)):
            state = apply_basket_oms_event(state, event)
            await self._store.save(group_key, state)
        return state

    async def _recover(
        self,
        group_key: str,
        state: BasketPortfolioStateV1,
        entries: Sequence[OrderIntentV2],
    ) -> BasketPortfolioStateV1:
        action = state.recovery_action
        if action == "halt":
            if state.status != "HALTED":
                state = apply_basket_oms_event(
                    state,
                    BasketOmsEventV1(
                        schemaVersion="basket-oms-event.v1",
                        eventId=f"event:{state.strategy_intent.position_group_id}:halt",
                        eventType="HALT",
                        reason="basket failurePolicy=halt",
                        eventTime=state.available_at,
                        availableAt=state.available_at,
                    ),
                )
                await self._store.save(group_key, state)
            return state
        if action == "complete":
            return await self._complete_missing_legs(group_key, state, entries)
        if action != "unwind":
            return state

        if state.status == "BROKEN_HEDGE":
            state = apply_basket_oms_event(
                state,
                BasketOmsEventV1(
                    schemaVersion="basket-oms-event.v1",
                    eventId=f"event:{state.strategy_intent.position_group_id}:compensation-start",
                    eventType="COMPENSATION_STARTED",
                    reason="deterministic unwind after broken hedge",
                    eventTime=state.available_at,
                    availableAt=state.available_at,
                ),
            )
            await self._store.save(group_key, state)
        entry_by_leg = {str(intent.leg_id): intent for intent in entries}
        for leg in sorted(state.legs, key=lambda item: item.leg_id):
            exposed = abs(Decimal(leg.net_quantity_decimal))
            if exposed == 0:
                continue
            entry = entry_by_leg[leg.leg_id]
            exit_intent = project_runtime_exit_order_intent(
                entry,
                quantity=exposed,
                trigger_type="basket-compensation",
                trigger_id=f"compensate:{state.strategy_intent.position_group_id}:{leg.leg_id}",
                event_time=state.strategy_intent.available_at,
            )
            state = register_basket_order_intents(state, [exit_intent])
            await self._store.save(group_key, state)
            state = await self._submit_and_persist(group_key, state, exit_intent)
        return state

    async def _complete_missing_legs(
        self,
        group_key: str,
        state: BasketPortfolioStateV1,
        entries: Sequence[OrderIntentV2],
    ) -> BasketPortfolioStateV1:
        entry_by_leg = {str(intent.leg_id): intent for intent in entries}
        for leg in sorted(state.legs, key=lambda item: item.leg_id):
            missing = Decimal(leg.target_quantity_decimal) - abs(
                Decimal(leg.net_quantity_decimal)
            )
            if missing <= 0:
                continue
            original = entry_by_leg[leg.leg_id]
            suffix = hashlib.sha256(
                f"{original.command_id}|complete|{missing}".encode()
            ).hexdigest()[:24]
            retry = original.model_copy(
                update={
                    "intent_id": f"order-intent:basket-complete:{suffix}",
                    "command_id": f"command:basket-complete:{suffix}",
                    "client_order_id": f"client-order:basket-complete:{suffix}",
                    "quantity_decimal": str(missing),
                }
            )
            state = register_basket_order_intents(state, [retry])
            await self._store.save(group_key, state)
            state = await self._submit_and_persist(group_key, state, retry)
            if state.status == "BROKEN_HEDGE":
                break
        return state

    @staticmethod
    def _validate_restored_identity(
        state: BasketPortfolioStateV1,
        strategy: StrategyIntentV2,
        entries: Sequence[OrderIntentV2],
    ) -> None:
        if (
            state.strategy_intent.strategy_intent_id != strategy.strategy_intent_id
            or state.strategy_intent.position_group_id != strategy.position_group_id
            or state.deployment_id != strategy.deployment_id
        ):
            raise UnifiedRuntimeContractError(
                "restored Paper basket state does not match requested strategy identity"
            )
        requested = {(item.command_id, item.client_order_id) for item in entries}
        restored_entries = {
            (item.command_id, item.client_order_id)
            for item in state.order_intents
            if not item.reduce_only
            and not item.command_id.startswith("command:basket-complete:")
        }
        if requested != restored_entries:
            raise UnifiedRuntimeContractError(
                "restored Paper basket entry identities do not match requested commands"
            )


class RepositoryPaperBasketStateStore:
    """Persist canonical basket state in the existing position_groups metadata."""

    def __init__(
        self,
        *,
        repository: Any,
        deployment: Mapping[str, Any],
        symbol_label: str,
    ) -> None:
        self._repository = repository
        self._deployment = dict(deployment)
        self._symbol_label = symbol_label

    async def load(self, group_key: str) -> BasketPortfolioStateV1 | None:
        row = await self._repository.get_position_group_by_key(group_key)
        if row is None:
            return None
        payload = dict(row.get("metadata") or {}).get("basketPortfolioState")
        if not isinstance(payload, Mapping):
            raise UnifiedRuntimeContractError(
                "Paper basket position group is missing canonical persisted state"
            )
        return BasketPortfolioStateV1.model_validate(payload)

    async def save(self, group_key: str, state: BasketPortfolioStateV1) -> None:
        row = await self._repository.get_position_group_by_key(group_key)
        metadata = {
            "source": "u2_paper_basket_coordinator",
            "groupType": "basket",
            "basketPortfolioState": state.model_dump(
                mode="json", by_alias=True, exclude_none=True
            ),
        }
        if row is None:
            row = await self._repository.create_position_group(
                group_key=group_key,
                package_id=int(self._deployment["package_id"]),
                version_id=int(self._deployment["version_id"]),
                deployment_id=int(self._deployment["deployment_id"]),
                symbol=self._symbol_label,
                metadata=metadata,
            )
        gross_realized = sum(
            Decimal(leg.realized_pnl_decimal) for leg in state.legs
        )
        await self._repository.update_position_group_snapshot(
            int(row["position_group_id"]),
            status=state.status.lower(),
            net_quantity=None,
            realized_pnl=float(gross_realized),
            unrealized_pnl=None,
            metadata=metadata,
            close_group=state.status == "CLOSED",
        )


__all__ = [
    "PaperBasketCoordinator",
    "PaperBasketStateStore",
    "PaperBasketSubmitter",
    "RepositoryPaperBasketStateStore",
    "paper_basket_group_key",
    "require_paper_basket_canary",
]
