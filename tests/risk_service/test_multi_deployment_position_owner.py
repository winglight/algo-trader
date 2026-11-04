"""Regression for the VPS MNQ incident: reverse rules cannot select the owner."""
from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError
from src.orders.models import OrderRecord, OrderSide, OrderStatus, OrderType
from src.orders.routes.orders import _record_payload
from src.orders.service import OrderExecutionService
from src.risk.engine import PositionRiskContext
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.spec_runtime import SpecEEStateStore, SpecRiskRuntimeRegistry, build_spec_runtime_record
from src.risk_service.state import RiskStateStore


OPENED = datetime(2026, 11, 4, 5, 0, 8, tzinfo=timezone.utc)


def runtime(deployment, *, atr=False, reverse=False, kind="non_ml"):
    return build_spec_runtime_record({
        "workflowId": f"wf-owner-{deployment}", "strategyId": f"strategy-{deployment}",
        "specHash": f"hash-{deployment}",
        "metadata": {"deploymentId": deployment, "symbol": "MNQ", "runtimeKind": kind},
        "exitEngineSpec": {
            "schemaVersion": "ee.v2", "eeSpecId": f"ee-{deployment}", "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position", "runtime": {"timeframe": "5m"},
                "layers": {
                    "risk": [{"ruleId": "hard_stop.atr_multiple" if atr else "hard_stop.fixed_points",
                              "layer": "risk", "type": "hardStop", "enabled": True,
                              "params": {"mode": "atr_multiple" if atr else "fixed_points",
                                         "value": 2 if atr else 40, "unit": "atr" if atr else "points"}}],
                    "profit": [{"ruleId": "take_profit.rr", "layer": "profit", "type": "takeProfit",
                                "enabled": True, "params": {"mode": "risk_reward", "rr": 6 if atr else 2}}],
                    "state": ([{"ruleId": "reverse_signal.reduce_then_close", "layer": "state",
                                "type": "reverseSignal", "enabled": True,
                                "params": {"policy": "close_only", "ownershipScope": "any_route"}}]
                              if reverse else []),
                },
            },
        },
    })


def fill(identifier, owner, *, opened, side=OrderSide.BUY, effect="OPEN"):
    return OrderRecord(
        id=identifier, symbol="MNQ", local_symbol="MNQZ6", sec_type="FUT",
        contract_fingerprint="conid:815824267", account="SYNTHETIC",
        side=side, status=OrderStatus.FILLED, order_type=OrderType.MARKET,
        quantity=1, filled_quantity=1, executed_at=opened, position_effect=effect,
        deployment_id=owner.metadata["deploymentId"], metrics_owner_id=f"spec-deployment:{owner.metadata['deploymentId']}",
        workflow_id=owner.workflow_id, spec_hash=owner.spec_hash,
    )


class Orders:
    """Redacted list and the same scope proof used by the production detail API."""
    def __init__(self, records):
        self.records = records
        self.checked_deployments = set()

    async def list_orders(self, params):
        size, page = params.get("page_size", 100), params.get("page", 1)
        items = [_record_payload(row) for row in self.records]
        return {"items": items[(page - 1) * size:page * size], "total": len(items)}

    async def get_order_for_spec_exit(self, identifier, scope):
        self.checked_deployments.add(scope["expected_deployment_id"])
        row = next(row for row in self.records if row.id == identifier)
        if not OrderExecutionService.spec_exit_record_matches_scope(row, scope):
            raise OrdersClientResponseError(404, "Order not found")
        return {**_record_payload(row), "scopeVerified": "spec-exit.v1"}


async def setup(*, kind="non_ml", atr=True):
    registry = SpecRiskRuntimeRegistry()
    old, current = runtime(44, reverse=True), runtime(6, atr=atr, kind=kind)
    registry.register(old)
    registry.register(current)
    orders = Orders([
        fill(656, current, opened=OPENED),
        fill(588, old, opened=OPENED - timedelta(hours=13), side=OrderSide.SELL, effect="CLOSE"),
        fill(586, old, opened=OPENED - timedelta(hours=14)),
    ])
    store = RiskStateStore(position_epsilon=1e-6)
    positions = await store.update_positions({"positions": [{
        "symbol": "MNQ", "position": 1, "avg_cost": 27938.555,
        "account": "SYNTHETIC", "local_symbol": "MNQZ6", "contract_id": 815824267,
    }]})
    await store.update_price({"symbol": "MNQ", "last": 27938.555})
    bars = [{"timestamp": (OPENED + timedelta(minutes=5 * i)).isoformat(),
             "high": 28000, "low": 27970, "close": 27985} for i in range(16)]
    await store.update_atr_from_bars("MNQ", bars, source_timeframe="5m", lookback=14)
    service = RiskService(RiskServiceSettings(), state_store=store, orders_client=orders,
                          spec_runtime_registry=registry, spec_ee_state_store=SpecEEStateStore())
    return service, positions[0], orders, current


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["non_ml", "ml"])
async def test_attribution_includes_owner_without_reverse_signal_rule(kind):
    service, position, orders, current = await setup(kind=kind)
    identities, opened = await service._load_open_position_strategy_identity_snapshot(position)
    assert "spec-deployment:6" in identities
    assert "spec-deployment:44" not in identities
    assert opened == OPENED
    assert orders.checked_deployments == {6, 44}


@pytest.mark.asyncio
async def test_summary_uses_current_owner_atr_and_rr_instead_of_other_deployment_fixed_prices():
    service, _position, _orders, _current = await setup()
    summary = await service.exit_engine_summary(symbol="MNQ")
    item = summary["items"][0]
    assert item["settings"]["active_rule_id"] == "spec-ee:strategy-6:strategy_ee"
    assert item["runtime"]["atr_value"] == pytest.approx(30)
    assert item["runtime"]["stop_loss_price"] == pytest.approx(27938.555 - 60)
    assert item["runtime"]["take_profit_price"] == pytest.approx(27938.555 + 360)


@pytest.mark.asyncio
async def test_exit_binds_actual_opening_lifecycle_and_owner():
    service, position, _orders, current = await setup(atr=False)
    await service.refresh_spec_position_management(position)
    context = PositionRiskContext(symbol=position.symbol, quantity=1, avg_cost=position.avg_cost,
                                  account=position.account, local_symbol=position.local_symbol,
                                  contract_id=position.contract_id, market_price=28590)
    owner, decision, _trace = await service._evaluate_spec_exit_decision(context)
    assert owner is current
    assert decision["action"]["type"] == "EXIT_POSITION"
    assert service._spec_position_opened_at(context) == OPENED
    assert service._protective_order_position_metadata(context)["expected_position_opened_at"] == OPENED.isoformat()


@pytest.mark.asyncio
async def test_missing_atr_does_not_turn_rr_into_a_fixed_point_take_profit():
    service, position, _orders, current = await setup()
    # No ATR bars on cold start: keep the owned ATR policy and missing targets.
    service._state_store = RiskStateStore(position_epsilon=1e-6)
    await service._state_store.update_positions({"positions": [{
        "symbol": "MNQ", "position": 1, "avg_cost": position.avg_cost,
        "account": position.account, "local_symbol": position.local_symbol,
        "contract_id": position.contract_id,
    }]})
    await service._state_store.update_price({"symbol": "MNQ", "last": position.avg_cost})
    item = (await service.exit_engine_summary(symbol="MNQ"))["items"][0]
    assert item["settings"]["stop_loss_mode"] == "atr"
    assert item["runtime"]["atr_value"] is None
    assert item["runtime"]["stop_loss_price"] is None
    assert item["runtime"]["take_profit_price"] is None
    owner, decision, _trace = await service._evaluate_spec_exit_decision(PositionRiskContext(
        symbol=position.symbol, quantity=1, avg_cost=position.avg_cost, market_price=28590,
        account=position.account, local_symbol=position.local_symbol, contract_id=position.contract_id,
    ))
    assert owner is current
    assert decision["action"]["type"] not in {"EXIT_POSITION", "REDUCE_POSITION"}


@pytest.mark.asyncio
async def test_summary_cannot_reuse_same_price_old_lifecycle_targets():
    service, position, _orders, current = await setup()
    stale = service._spec_ee_state_store.get_or_create(
        record=current, symbol=position.symbol, quantity=1, avg_cost=position.avg_cost,
        side="long", position_opened_at=OPENED - timedelta(days=2),
        local_symbol=position.local_symbol, contract_id=position.contract_id,
    )
    stale.risk.current_stop_price = 27898.555
    stale.risk.current_take_profit_price = 28018.555
    item = (await service.exit_engine_summary(symbol="MNQ"))["items"][0]
    assert item["runtime"]["stop_loss_price"] == pytest.approx(27938.555 - 60)
    assert item["runtime"]["take_profit_price"] == pytest.approx(27938.555 + 360)
