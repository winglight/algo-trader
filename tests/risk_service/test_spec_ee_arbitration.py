from __future__ import annotations

import pytest

from src.orders.models import OrderSource
from src.risk.engine import PositionRiskContext
from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.spec_runtime import SpecEEStateStore, SpecRiskRuntimeRegistry, build_spec_runtime_record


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


class _AccountSparseOrdersClient(_OrdersClient):
    async def list_orders(self, params):
        self.list_calls += 1
        if params.get("account"):
            return {"items": [], "total": 0}
        return {"items": list(self.items), "total": len(self.items)}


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


def _fixed_points_registry() -> SpecRiskRuntimeRegistry:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-852022f9be",
                "strategyId": "strategy-studio-20260424093842-7fbb6c__wf-852022f9be",
                "specHash": "hash-fixed",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.mean_reversion_time_stop",
                    "enabled": True,
                    "mode": "strategy_first",
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "templateId": "ee_template.mean_reversion_time_stop",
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
                                    "ruleId": "hard_stop.fixed_points",
                                    "type": "hardStop",
                                    "layer": "risk",
                                    "enabled": True,
                                    "params": {
                                        "mode": "fixed_points",
                                        "unit": "points",
                                        "value": 40,
                                        "orderType": "stop_market",
                                    },
                                }
                            ],
                            "profit": [],
                            "state": [],
                        },
                    },
                    "fallbackPolicy": {
                        "whenStrategyEEMissing": "use_legacy_asset_ee",
                        "whenSameSymbolConflicts": "strategy_overrides_asset",
                    },
                },
                "metadata": {
                    "deploymentId": 7,
                    "symbolOverride": "MNQ",
                    "strategyName": "MNQ 5m Buy the Dip Mean Reversion",
                },
            }
        )
    )
    return registry


def _profit_giveback_registry() -> SpecRiskRuntimeRegistry:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-179d25a865",
                "strategyId": "guest-default-workspace__wf-179d25a865",
                "specHash": "hash-giveback",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.intraday_trend_atr_trailing",
                    "enabled": True,
                    "mode": "strategy_first",
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "templateId": "ee_template.intraday_trend_atr_trailing",
                        "runtime": {"timeframe": "5m"},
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
                                    "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.5},
                                }
                            ],
                            "profit": [
                                {
                                    "ruleId": "profit_giveback.percent",
                                    "type": "profitGiveback",
                                    "layer": "profit",
                                    "enabled": True,
                                    "params": {"action": "exit_position", "maxGivebackPercent": 30},
                                }
                            ],
                            "state": [],
                        },
                    },
                    "fallbackPolicy": {
                        "whenStrategyEEMissing": "use_legacy_asset_ee",
                        "whenSameSymbolConflicts": "strategy_overrides_asset",
                    },
                },
                "metadata": {
                    "deploymentId": 8,
                    "symbolOverride": "MNQ",
                    "strategyName": "TrendTracker 2.1 Pro v2",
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
async def test_spec_strategy_ee_shadows_anonymous_asset_strategy_exit(monkeypatch) -> None:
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
    assert orders.list_calls == 2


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
    notes = submission.notes or ""
    assert "Strategy EE hard_stop.atr_multiple requested EXIT_POSITION" in notes
    assert "SHORT market price 102 >= hard stop threshold 101.5" in notes
    assert "entry 100 + ATR 1 * 1.5 = 1.5 points" in notes
    assert "breach 0.5 points" in notes
    assert "mode=atr_multiple" in notes
    assert "strategy_exit_stop_loss" not in (submission.notes or "")
    assert submission.raw_payload is not None
    metadata = submission.raw_payload["metadata"]
    assert metadata["target_price"] == 101.5
    assert metadata["stop_threshold"] == 101.5
    assert metadata["breach_points"] == 0.5
    assert metadata["rule_value"] == 1.5


@pytest.mark.asyncio
async def test_spec_profit_giveback_exit_notes_include_threshold_and_percent(monkeypatch) -> None:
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
        spec_runtime_registry=_profit_giveback_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=110.0,
            atr_value=10.0,
        )
    )
    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=106.0,
            atr_value=10.0,
        )
    )

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    notes = submission.notes or ""
    assert "Strategy EE profit_giveback.percent requested EXIT_POSITION" in notes
    assert "LONG market price 106 <= giveback threshold 107" in notes
    assert "entry 100 + retained profit 7 points" in notes
    assert "MFE 10 points" in notes
    assert "activation threshold 10 points" in notes
    assert "current profit 6 points" in notes
    assert "allowed retained profit 7 points" in notes
    assert "giveback 4 points" in notes
    assert "maxGivebackPercent=30%" in notes
    assert "minMfeAtrMultiple=1" in notes
    assert submission.raw_payload is not None
    metadata = submission.raw_payload["metadata"]
    assert metadata["max_giveback_percent"] == 30
    assert metadata["mfe_points"] == 10
    assert metadata["min_mfe_atr_multiple"] == 1
    assert metadata["min_mfe_points"] == 10
    assert metadata["unrealized_pnl_points"] == 6
    assert metadata["allowed_profit_points"] == 7
    assert metadata["giveback_points"] == 4
    assert metadata["giveback_threshold"] == 107


def test_spec_exit_note_formatter_includes_thresholds_values_and_conclusions_for_exit_rules() -> None:
    service = RiskService(RiskServiceSettings())
    context = PositionRiskContext(
        symbol="MNQ",
        account="DU123",
        quantity=1.0,
        avg_cost=100.0,
        market_price=120.0,
        atr_value=10.0,
    )

    take_profit_message, take_profit_metrics = service._format_spec_exit_message(
        ee_rule_id="take_profit.rr",
        action_type="EXIT_POSITION",
        reason="take_profit_rr",
        side="long",
        quantity=1.0,
        context=context,
        action={"targetPrice": 120},
        explanation={
            "currentRR": 2,
            "initialRiskPoints": 10,
            "takeProfitPoints": 20,
            "unrealizedPnLPoints": 20,
        },
        rule_layer="profit",
        rule_type="takeProfit",
        rule_params={"mode": "risk_reward", "rr": 2, "action": "exit_position"},
    )
    assert "LONG market price 120 >= take profit threshold 120" in take_profit_message
    assert "initial risk 10 * RR 2 = 20 points" in take_profit_message
    assert "currentRR 2 >= rr 2" in take_profit_message
    assert "rr=2" in take_profit_message
    assert take_profit_metrics["take_profit_threshold"] == 120
    assert take_profit_metrics["rr"] == 2
    assert take_profit_metrics["initial_risk_points"] == 10

    max_loss_message, max_loss_metrics = service._format_spec_exit_message(
        ee_rule_id="max_unrealized_loss.points",
        action_type="EXIT_POSITION",
        reason="max_unrealized_loss",
        side="long",
        quantity=1.0,
        context=PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=91.0,
        ),
        action={"targetPrice": 92},
        explanation={"maxLossPoints": 8, "unrealizedPnLPoints": -9},
        rule_layer="risk",
        rule_type="maxUnrealizedLoss",
        rule_params={"value": 8, "unit": "points", "action": "exit_position"},
    )
    assert "LONG market price 91 <= max loss threshold 92" in max_loss_message
    assert "entry 100 - max loss 8 points" in max_loss_message
    assert "current PnL -9 points" in max_loss_message
    assert "maxLossPoints=8" in max_loss_message
    assert max_loss_metrics["max_loss_threshold"] == 92
    assert max_loss_metrics["max_loss_points"] == 8

    time_message, time_metrics = service._format_spec_exit_message(
        ee_rule_id="time_stop.not_profitable",
        action_type="EXIT_POSITION",
        reason="time_stop_not_profitable",
        side="long",
        quantity=1.0,
        context=PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=99.0,
        ),
        action={},
        explanation={"maxHoldingBars": 4, "holdingBars": 4, "unrealizedPnLPoints": -1},
        rule_layer="risk",
        rule_type="timeStop",
        rule_params={"maxHoldingBars": 4, "onlyWhenNotProfitable": True},
    )
    assert "holdingBars 4 >= maxHoldingBars 4" in time_message
    assert "current PnL -1 points <= 0" in time_message
    assert "maxHoldingBars=4" in time_message
    assert time_metrics["max_holding_bars"] == 4
    assert time_metrics["holding_bars"] == 4

    stale_message, stale_metrics = service._format_spec_exit_message(
        ee_rule_id="stale_data.freeze_or_exit",
        action_type="EXIT_POSITION",
        reason="stale_data",
        side="long",
        quantity=1.0,
        context=context,
        action={},
        explanation={"maxDataAgeSeconds": 10, "dataAgeSeconds": 15, "conclusion": "EXIT_POSITION"},
        rule_layer="risk",
        rule_type="staleDataExit",
        rule_params={"maxDataAgeSeconds": 10, "exitIfPositionOpen": True},
    )
    assert "dataAgeSeconds 15 > maxDataAgeSeconds 10" in stale_message
    assert "conclusion EXIT_POSITION" in stale_message
    assert "maxDataAgeSeconds=10" in stale_message
    assert stale_metrics["max_data_age_seconds"] == 10
    assert stale_metrics["data_age_seconds"] == 15

    partial_message, partial_metrics = service._format_spec_exit_message(
        ee_rule_id="partial_take_profit.rr_ladder",
        action_type="PARTIAL_EXIT",
        reason="partial_take_profit",
        side="long",
        quantity=4.0,
        context=PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=4.0,
            avg_cost=100.0,
            market_price=115.0,
        ),
        action={"targetPrice": 115, "closePercent": 0.25},
        explanation={
            "currentRR": 1.5,
            "atRR": 1.5,
            "initialRiskPoints": 10,
            "takeProfitPoints": 15,
            "closePercent": 0.25,
        },
        rule_layer="profit",
        rule_type="partialTakeProfit",
        rule_params={"levels": [{"atRR": 1.5, "closePercent": 0.25}], "onceOnly": True},
    )
    assert "LONG market price 115 >= partial take profit threshold 115" in partial_message
    assert "currentRR 1.5 >= atRR 1.5" in partial_message
    assert "closePercent 0.25" in partial_message
    assert "atRR=1.5" in partial_message
    assert "closePercent=0.25" in partial_message
    assert partial_metrics["take_profit_threshold"] == 115
    assert partial_metrics["at_rr"] == 1.5
    assert partial_metrics["close_percent"] == 0.25


@pytest.mark.asyncio
async def test_spec_exit_does_not_use_mismatched_single_runtime_for_spec_position(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 3,
                "filled_quantity": 3,
                "metrics_owner_id": "spec-deployment:8",
                "strategy": "guest-default-workspace__wf-179d25a865",
                "strategy_name": "TrendTracker 2.1 Pro v2",
                "workflow_id": "wf-179d25a865",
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
                    "position": -3,
                    "avg_cost": 28583.19,
                    "account": "DU123",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_fixed_points_registry(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-3.0,
            avg_cost=28583.19,
            market_price=28627.0,
            atr_value=40.892857142857146,
        )
    )

    assert orders.list_calls == 1
    assert orders.submissions == []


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


@pytest.mark.asyncio
async def test_spec_strategy_key_position_shadows_legacy_exit_when_runtime_registry_is_empty(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 4,
                "filled_quantity": 4,
                "strategy": "guest-default-workspace__wf-179d25a865",
                "strategy_name": "TrendTracker 2.1 Pro v2",
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -4,
                    "avg_cost": 28845.75,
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
            quantity=-4.0,
            avg_cost=28845.75,
            market_price=28888.0,
            atr_value=43.25,
        )
    )

    assert orders.list_calls == 1
    assert orders.submissions == []


@pytest.mark.asyncio
async def test_spec_position_attribution_uses_accountless_entry_order_metadata(monkeypatch) -> None:
    orders = _AccountSparseOrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "account": None,
                "strategy": "guest-default-workspace__wf-179d25a865",
                "raw_payload": {
                    "metadata": {
                        "metricsOwnerId": "spec-deployment:8",
                        "deploymentId": 8,
                        "strategyId": "guest-default-workspace__wf-179d25a865",
                    }
                },
            },
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "account": None,
                "strategy": "guest-default-workspace__wf-179d25a865",
                "raw_payload": {
                    "metadata": {
                        "metricsOwnerId": "spec-deployment:8",
                        "deploymentId": 8,
                        "strategyId": "guest-default-workspace__wf-179d25a865",
                    }
                },
            },
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -2,
                    "avg_cost": 28707.69,
                    "account": "DU9956252",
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
    service.engine.upsert_rule(_strategy_exit_rule())

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU9956252",
            quantity=-2.0,
            avg_cost=28707.69,
            market_price=28911.5,
            atr_value=173.72,
        )
    )

    assert orders.list_calls == 2
    assert orders.submissions == []
