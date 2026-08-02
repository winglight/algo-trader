from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from ati_shared_sdk.common.basket_oms import (
    BasketOmsEventV1,
    BasketPortfolioStateV1,
    create_basket_portfolio_state,
)
from ati_shared_sdk.common.schemas.unified_runtime import UnifiedRuntimeContractError
from ati_shared_sdk.common.schemas.unified_runtime_state import OrderIntentV2, StrategyIntentV2
from src.strategy_spec_service.paper_basket_coordinator import (
    PaperBasketCoordinator,
    RepositoryPaperBasketStateStore,
    paper_basket_group_key,
    require_paper_basket_canary,
)

PLAN_HASH = "a" * 64
T0 = "2026-08-02T01:00:00Z"


class MemoryStateStore:
    def __init__(self) -> None:
        self.payloads: dict[str, dict[str, Any]] = {}
        self.save_count = 0

    async def load(self, group_key: str) -> BasketPortfolioStateV1 | None:
        payload = self.payloads.get(group_key)
        return None if payload is None else BasketPortfolioStateV1.model_validate(payload)

    async def save(self, group_key: str, state: BasketPortfolioStateV1) -> None:
        self.payloads[group_key] = state.model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        self.save_count += 1


def _strategy(*, failure_policy: str = "unwind") -> StrategyIntentV2:
    return StrategyIntentV2(
        schemaVersion="strategy-intent.v2",
        strategyIntentId="strategy-intent:paper-pairs:1",
        workflowId="workflow:paper-pairs:1",
        deploymentId="deployment:paper:1",
        operation="ENTER",
        positionGroupId="position-group:paper-pairs:1",
        targets=[
            {"instrumentId": "instrument:MNQ", "targetQuantityDecimal": "1", "reason": "long"},
            {"instrumentId": "instrument:MES", "targetQuantityDecimal": "2", "reason": "short"},
        ],
        groupPolicy={"coordinated": True, "failurePolicy": failure_policy},
        eventTime=T0,
        availableAt=T0,
    )


def _orders() -> list[OrderIntentV2]:
    rows = (
        ("mnq", "instrument:MNQ", "BUY", "1"),
        ("mes", "instrument:MES", "SELL", "2"),
    )
    return [
        OrderIntentV2(
            schemaVersion="order-intent.v2",
            intentId=f"order-intent:{leg}:entry",
            commandId=f"command:{leg}:entry",
            clientOrderId=f"client-order:{leg}:entry",
            strategyIntentId="strategy-intent:paper-pairs:1",
            positionGroupId="position-group:paper-pairs:1",
            legId=f"leg:{leg}",
            instrumentId=instrument,
            executionTargetId="execution-target:paper:1",
            side=side,
            quantityDecimal=quantity,
            orderType="MARKET",
            timeInForce="DAY",
            reduceOnly=False,
            riskDecisionId=f"risk-decision:{leg}:entry",
            executionPolicyId="execution-policy:paper-pairs:1",
            effectiveRuntimePlanHash=PLAN_HASH,
            eventTime=T0,
            availableAt=T0,
        )
        for leg, instrument, side, quantity in rows
    ]


def _fill(
    intent: OrderIntentV2,
    *,
    event_id: str,
    quantity: str,
    price: str,
    timestamp: str,
) -> BasketOmsEventV1:
    return BasketOmsEventV1(
        schemaVersion="basket-oms-event.v1",
        eventId=event_id,
        eventType="FILL",
        commandId=intent.command_id,
        clientOrderId=intent.client_order_id,
        quantityDecimal=quantity,
        priceDecimal=price,
        priceMultiplierDecimal="2",
        eventTime=timestamp,
        availableAt=timestamp,
    )


class RejectSecondLegSubmitter:
    def __init__(self, *, fail_first_compensation: bool = False) -> None:
        self.calls: list[str] = []
        self.fail_first_compensation = fail_first_compensation

    async def submit(
        self, intent: OrderIntentV2
    ) -> Sequence[BasketOmsEventV1]:
        self.calls.append(intent.command_id)
        if intent.reduce_only:
            if self.fail_first_compensation:
                self.fail_first_compensation = False
                raise ConnectionError("paper adapter disconnected during compensation")
            return [
                _fill(
                    intent,
                    event_id="event:mnq:compensation-fill",
                    quantity=intent.quantity_decimal,
                    price="19998",
                    timestamp="2026-08-02T01:00:04Z",
                )
            ]
        if intent.instrument_id == "instrument:MNQ":
            return [
                _fill(
                    intent,
                    event_id="event:mnq:partial",
                    quantity="0.5",
                    price="20000",
                    timestamp="2026-08-02T01:00:01Z",
                )
            ]
        return [
            BasketOmsEventV1(
                schemaVersion="basket-oms-event.v1",
                eventId="event:mes:reject",
                eventType="REJECTED",
                commandId=intent.command_id,
                clientOrderId=intent.client_order_id,
                reason="paper fixture second-leg reject",
                eventTime="2026-08-02T01:00:02Z",
                availableAt="2026-08-02T01:00:02Z",
            )
        ]


@pytest.mark.anyio
async def test_paper_second_leg_reject_unwinds_exposure() -> None:
    store = MemoryStateStore()
    submitter = RejectSecondLegSubmitter()
    final = await PaperBasketCoordinator(
        store=store,
        submitter=submitter,
        capability_enabled=True,
    ).execute(
        environment="paper",
        state_id="basket-state:paper:1",
        run_id="run:paper:1",
        strategy_intent=_strategy(),
        entry_order_intents=_orders(),
    )

    assert final.status == "CLOSED"
    assert all(leg.net_quantity_decimal == "0" for leg in final.legs)
    assert len(submitter.calls) == 3
    assert submitter.calls[-1].startswith("command:runtime-exit:")
    assert store.save_count >= 6


@pytest.mark.anyio
async def test_paper_restart_resumes_persisted_compensation_without_reentering() -> None:
    store = MemoryStateStore()
    first_submitter = RejectSecondLegSubmitter(fail_first_compensation=True)
    coordinator = PaperBasketCoordinator(
        store=store,
        submitter=first_submitter,
        capability_enabled=True,
    )
    with pytest.raises(ConnectionError, match="disconnected"):
        await coordinator.execute(
            environment="paper",
            state_id="basket-state:paper:restart",
            run_id="run:paper:restart",
            strategy_intent=_strategy(),
            entry_order_intents=_orders(),
        )

    group_key = paper_basket_group_key(_strategy())
    interrupted = await store.load(group_key)
    assert interrupted is not None
    assert interrupted.status == "COMPENSATING"

    resumed_submitter = RejectSecondLegSubmitter()
    final = await PaperBasketCoordinator(
        store=store,
        submitter=resumed_submitter,
        capability_enabled=True,
    ).execute(
        environment="paper",
        state_id="basket-state:ignored-after-restore",
        run_id="run:paper:restart",
        strategy_intent=_strategy(),
        entry_order_intents=_orders(),
    )

    assert final.status == "CLOSED"
    assert len(resumed_submitter.calls) == 1
    assert resumed_submitter.calls[0].startswith("command:runtime-exit:")


class CompleteMissingLegSubmitter:
    def __init__(self) -> None:
        self.rejected_original_mes = False

    async def submit(
        self, intent: OrderIntentV2
    ) -> Sequence[BasketOmsEventV1]:
        if intent.instrument_id == "instrument:MNQ":
            return [
                _fill(
                    intent,
                    event_id="event:mnq:full",
                    quantity="1",
                    price="20000",
                    timestamp="2026-08-02T01:00:01Z",
                )
            ]
        if not intent.command_id.startswith("command:basket-complete:"):
            self.rejected_original_mes = True
            return [
                BasketOmsEventV1(
                    schemaVersion="basket-oms-event.v1",
                    eventId="event:mes:initial-reject",
                    eventType="REJECTED",
                    commandId=intent.command_id,
                    clientOrderId=intent.client_order_id,
                    eventTime="2026-08-02T01:00:02Z",
                    availableAt="2026-08-02T01:00:02Z",
                )
            ]
        return [
            _fill(
                intent,
                event_id="event:mes:retry-fill",
                quantity="2",
                price="6000",
                timestamp="2026-08-02T01:00:03Z",
            )
        ]


@pytest.mark.anyio
async def test_paper_complete_policy_retries_missing_leg_once() -> None:
    submitter = CompleteMissingLegSubmitter()
    final = await PaperBasketCoordinator(
        store=MemoryStateStore(),
        submitter=submitter,
        capability_enabled=True,
    ).execute(
        environment="paper",
        state_id="basket-state:paper:complete",
        run_id="run:paper:complete",
        strategy_intent=_strategy(failure_policy="complete"),
        entry_order_intents=_orders(),
    )
    assert submitter.rejected_original_mes is True
    assert final.status == "OPEN"
    assert {leg.net_quantity_decimal for leg in final.legs} == {"-2", "1"}


def test_live_and_default_disabled_paper_capability_fail_closed() -> None:
    with pytest.raises(UnifiedRuntimeContractError, match="Live.*disabled"):
        require_paper_basket_canary(environment="live", capability_enabled=True)
    with pytest.raises(UnifiedRuntimeContractError, match="disabled by default"):
        require_paper_basket_canary(environment="paper", capability_enabled=False)


class FakePositionGroupRepository:
    def __init__(self) -> None:
        self.row: dict[str, Any] | None = None

    async def get_position_group_by_key(self, group_key: str) -> dict[str, Any] | None:
        if self.row is None or self.row["group_key"] != group_key:
            return None
        return dict(self.row)

    async def create_position_group(self, **kwargs: Any) -> dict[str, Any]:
        self.row = {
            "position_group_id": 41,
            "group_key": kwargs["group_key"],
            "metadata": dict(kwargs["metadata"]),
        }
        return dict(self.row)

    async def update_position_group_snapshot(self, position_group_id: int, **kwargs: Any) -> None:
        assert position_group_id == 41
        assert self.row is not None
        self.row.update(status=kwargs["status"], metadata=dict(kwargs["metadata"]))


@pytest.mark.anyio
async def test_repository_store_roundtrips_canonical_state_in_position_group_metadata() -> None:
    repository = FakePositionGroupRepository()
    store = RepositoryPaperBasketStateStore(
        repository=repository,
        deployment={"package_id": 1, "version_id": 2, "deployment_id": 3},
        symbol_label="MNQ+MES",
    )
    state = create_basket_portfolio_state(
        state_id="basket-state:repository:1",
        run_id="run:paper:repository:1",
        strategy_intent=_strategy(),
        order_intents=_orders(),
    )
    group_key = paper_basket_group_key(_strategy())

    await store.save(group_key, state)
    restored = await store.load(group_key)

    assert restored == state
    assert repository.row is not None
    assert repository.row["status"] == "entering"
    assert repository.row["metadata"]["groupType"] == "basket"
