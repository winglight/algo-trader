from __future__ import annotations

import pytest

from src.orders.models import OrderSource
from src.risk.engine import PositionRiskContext
from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry, build_spec_runtime_record


class _OrdersClient:
    def __init__(self, items: list[dict[str, object]] | None = None) -> None:
        self.items = items or []
        self.submissions = []
        self.list_calls = 0

    async def list_orders(self, params):
        self.list_calls += 1
        return {"items": list(self.items), "total": len(self.items)}

    async def submit_order(self, submission):
        self.submissions.append(submission)
        return {"id": len(self.submissions), "status": "Submitted"}


def _strategy_exit_rule() -> RiskRule:
    return RiskRule(
        id="Exit Rule: Trail Atr",
        symbol="MNQ",
        enabled=True,
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        notes=(
            'exit_config: {"template_id":"1388","exit_mode":"fixed_rr",'
            '"stop_loss_mode":"offset","take_profit_mode":"rr",'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0}'
        ),
    )


def _registry() -> SpecRiskRuntimeRegistry:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-179d25a865",
                "strategyId": "guest-default-workspace__wf-179d25a865",
                "specHash": "hash-ee",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.intraday_trend_atr_trailing",
                    "enabled": True,
                    "mode": "strategy_first",
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "templateId": "ee_template.intraday_trend_atr_trailing",
                        "runtime": {
                            "timeframe": "5m",
                            "evaluationFrequency": "on_bar_close",
                            "priceSource": "last",
                            "allowIntrabarRiskExit": True,
                            "allowIntrabarProfitUpdate": False,
                        },
                        "arbitration": {
                            "decisionPolicy": "highest_priority",
                            "oneCloseActionPerEvaluation": True,
                            "profitLayerMayOnlyTightenRisk": True,
                        },
                        "layers": {
                            "risk": [
                                {
                                    "ruleId": "hard_stop.atr_multiple",
                                    "type": "hardStop",
                                    "layer": "risk",
                                    "enabled": True,
                                    "params": {"mode": "atr_multiple", "value": 1.5},
                                }
                            ],
                            "profit": [],
                            "state": [],
                        },
                    },
                    "legacyAssetEESpec": {
                        "schemaVersion": "legacy_asset_ee.v1",
                        "scope": "asset",
                        "compatibilityMode": True,
                        "source": "local_simulation_service",
                        "supportedModes": ["fixed_rr", "atr", "trail_atr"],
                        "activation": {"onlyWhenStrategyEEMissing": True},
                    },
                    "fallbackPolicy": {
                        "whenStrategyEEMissing": "use_legacy_asset_ee",
                        "whenSameSymbolConflicts": "strategy_overrides_asset",
                    },
                },
                "metadata": {
                    "deploymentId": 8,
                    "symbolOverride": "MNQ",
                },
            }
        )
    )
    return registry


@pytest.mark.asyncio
async def test_local_asset_strategy_exit_still_runs_without_spec_ee(monkeypatch) -> None:
    orders = _OrdersClient()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 100,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(RiskServiceSettings(), orders_client=orders, state_store=store)
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    service.engine.upsert_rule(_strategy_exit_rule())

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=98.5,
        )
    )

    assert len(orders.submissions) == 1
    assert orders.submissions[0].order_source is OrderSource.RISK
    assert orders.submissions[0].rule_id == "Exit Rule: Fixed Rr"
    assert "strategy_exit_stop_loss" in (orders.submissions[0].notes or "")


@pytest.mark.asyncio
async def test_spec_strategy_ee_shadows_anonymous_asset_strategy_exit_without_orders_io(monkeypatch) -> None:
    orders = _OrdersClient()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 100,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_registry(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    service.engine.upsert_rule(_strategy_exit_rule())

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=98.5,
        )
    )

    assert orders.submissions == []
    assert orders.list_calls == 0


@pytest.mark.asyncio
async def test_spec_strategy_ee_submits_spec_attributed_exit_when_hard_stop_crosses(monkeypatch) -> None:
    orders = _OrdersClient()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -1,
                    "avg_cost": 100,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_registry(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    service.engine.upsert_rule(_strategy_exit_rule())

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=102.0,
            atr_value=1.0,
        )
    )

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.order_source is OrderSource.RISK
    assert submission.strategy == "guest-default-workspace__wf-179d25a865"
    assert submission.metrics_owner_id == "spec-deployment:8"
    assert submission.deployment_id == 8
    assert submission.workflow_id == "wf-179d25a865"
    assert submission.ee_rule_id == "hard_stop.atr_multiple"
    assert submission.side.value == "BUY"
    assert submission.quantity == 1.0
    assert "Strategy EE hard_stop.atr_multiple requested EXIT_POSITION" in (submission.notes or "")
    assert "strategy_exit_stop_loss" not in (submission.notes or "")


@pytest.mark.asyncio
async def test_spec_managed_position_shadows_strategy_specific_local_exit_after_cached_attribution(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "metrics_owner_id": "spec-deployment:8",
                "strategy": "guest-default-workspace__wf-179d25a865",
                "deployment_id": 8,
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -1,
                    "avg_cost": 100,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_registry(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    service.engine.upsert_rule(
        RiskRule(
            id="dom-local-exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            stop_loss_offset=1.0,
            notes=(
                'exit_config: {"strategy_id":"dom-legacy","strategy_name":"Dom",'
                '"exit_mode":"fixed_rr","stop_loss_mode":"offset",'
                '"take_profit_mode":"rr","stop_loss_offset":1.0}'
            ),
        )
    )

    from src.risk_service.state import PositionState

    position = PositionState(
        symbol="MNQ",
        account="DU123",
        quantity=-1.0,
        avg_cost=100.0,
    )
    await service.refresh_spec_position_management(position)
    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=101.5,
        )
    )

    assert orders.list_calls == 1
    assert orders.submissions == []


@pytest.mark.asyncio
async def test_spec_position_attribution_is_loaded_before_legacy_exit_evaluation(monkeypatch) -> None:
    registry = _registry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-other",
                "strategyId": "guest-default-workspace__wf-other",
                "specHash": "hash-other",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.other",
                    "enabled": True,
                    "mode": "strategy_first",
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "templateId": "ee_template.scalping_fixed_rr",
                        "runtime": {"timeframe": "5m"},
                        "arbitration": {
                            "decisionPolicy": "highest_priority",
                            "oneCloseActionPerEvaluation": True,
                            "profitLayerMayOnlyTightenRisk": True,
                        },
                        "layers": {"risk": [], "profit": [], "state": []},
                    },
                    "fallbackPolicy": {
                        "whenStrategyEEMissing": "use_legacy_asset_ee",
                        "whenSameSymbolConflicts": "strategy_overrides_asset",
                    },
                },
                "metadata": {
                    "deploymentId": 9,
                    "symbolOverride": "MNQ",
                },
            }
        )
    )
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "metrics_owner_id": "spec-deployment:8",
                "strategy": "guest-default-workspace__wf-179d25a865",
                "deployment_id": 8,
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -1,
                    "avg_cost": 100,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=registry,
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    service.engine.upsert_rule(
        RiskRule(
            id="spec-deployment:8:fixed-exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            stop_loss_offset=1.0,
            notes=(
                'exit_config: {"strategy_id":"spec-deployment:8",'
                '"strategy_name":"TrendTracker 2.1 Pro v2",'
                '"exit_mode":"fixed_rr","stop_loss_mode":"offset",'
                '"take_profit_mode":"rr","stop_loss_offset":1.0}'
            ),
        )
    )

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=101.5,
        )
    )

    assert orders.list_calls == 1
    assert orders.submissions == []


@pytest.mark.asyncio
async def test_spec_deployment_position_shadows_legacy_exit_when_runtime_registry_is_empty(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 4,
                "filled_quantity": 4,
                "metrics_owner_id": "spec-deployment:8",
                "strategy": "guest-default-workspace__wf-179d25a865",
                "deployment_id": 8,
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 4,
                    "avg_cost": 28710.935,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=SpecRiskRuntimeRegistry(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    service.engine.upsert_rule(
        RiskRule(
            id="10",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            stop_loss_offset=1.0,
            take_profit_offset=2.0,
            notes=(
                'exit_config: {"template_id":"1388","exit_mode":"trail_atr",'
                '"atr_timeframe":"5m","stop_loss_mode":"atr","take_profit_mode":"atr",'
                '"stop_loss_offset":1.0,"take_profit_offset":2.0,'
                '"trailing_enabled":true,"trailing_offset":5.0}'
            ),
        )
    )

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=4.0,
            avg_cost=28710.935,
            market_price=28659.5,
            atr_value=50.0,
        )
    )

    assert orders.list_calls == 1
    assert orders.submissions == []
