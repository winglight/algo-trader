from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.orders.models import OrderSource, OrderType
from src.risk.engine import PositionRiskContext
from src.risk.models import RiskEventLevel, RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService, _SpecPositionManagementCacheEntry
from src.risk_service.state import RiskStateStore
from src.risk_service.spec_runtime import SpecEEStateStore, SpecRiskRuntimeRegistry, build_spec_runtime_record


class _OrdersClient:
    def __init__(self, items: list[dict[str, object]] | None = None) -> None:
        self.items = items or []
        self.submissions = []
        self.cancellations = []
        self.modifications = []
        self.list_calls = 0

    async def list_orders(self, params):
        self.list_calls += 1
        return {"items": list(self.items), "total": len(self.items)}

    async def submit_order(self, submission):
        self.submissions.append(submission)
        return {"id": len(self.submissions), "status": "Submitted"}

    async def cancel_order(self, **payload):
        self.cancellations.append(payload)
        return {"id": payload.get("id"), "status": "Cancelled"}

    async def modify_stop_order(self, **payload):
        self.modifications.append(payload)
        return {"id": payload.get("id"), "status": "Submitted", "stop_price": payload.get("stop_price")}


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
                "strategyId": "guest-default-context__wf-179d25a865",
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
                                    "params": {
                                        "mode": "atr_multiple",
                                        "value": 1.5,
                                        "triggerMode": "realtime_price",
                                        "monitorTimeframe": "5m",
                                    },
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
                "strategyId": "guest-default-context__wf-179d25a865",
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


def _time_stop_registry() -> SpecRiskRuntimeRegistry:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-time",
                "strategyId": "strategy-time",
                "specHash": "hash-time",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.time",
                    "enabled": True,
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "runtime": {"timeframe": "5m"},
                        "layers": {
                            "risk": [
                                {
                                    "ruleId": "hard_stop.fixed_points",
                                    "type": "hardStop",
                                    "layer": "risk",
                                    "enabled": True,
                                    "params": {"mode": "fixed_points", "unit": "points", "value": 40},
                                },
                                {
                                    "ruleId": "time_stop.not_profitable",
                                    "type": "timeStop",
                                    "layer": "risk",
                                    "enabled": True,
                                    "params": {
                                        "maxHoldingBars": 8,
                                        "onlyWhenNotProfitable": True,
                                        "action": "exit_position",
                                    },
                                },
                            ],
                            "profit": [],
                            "state": [],
                        },
                    },
                    "fallbackPolicy": {},
                },
                "metadata": {"deploymentId": 9, "symbolOverride": "MNQ"},
            }
        )
    )
    return registry


def test_collect_open_position_strategy_identities_rebuilds_open_lots() -> None:
    service = RiskService(RiskServiceSettings())
    old_opened_at = datetime(2026, 6, 12, 12, 35, 14, tzinfo=timezone.utc)
    old_closed_at = datetime(2026, 6, 12, 12, 41, 7, tzinfo=timezone.utc)
    new_opened_at = datetime(2026, 6, 12, 12, 45, 15, tzinfo=timezone.utc)

    identities, accumulated, opened_at = service._collect_open_position_strategy_identities(
        items=[
            {
                "id": 7624,
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 1,
                "executed_at": old_closed_at.isoformat(),
                "account": "DU123",
                "position_effect": "CLOSE",
            },
            {
                "id": 7622,
                "symbol": "MNQ",
                "side": "SELL",
                "filled_quantity": 1,
                "executed_at": new_opened_at.isoformat(),
                "account": "DU123",
                "strategy": "strategy-time",
                "deployment_id": 9,
                "position_effect": "OPEN",
            },
            {
                "id": 7617,
                "symbol": "MNQ",
                "side": "SELL",
                "filled_quantity": 1,
                "executed_at": old_opened_at.isoformat(),
                "account": "DU123",
                "strategy": "strategy-time",
                "deployment_id": 9,
                "position_effect": "OPEN",
            },
        ],
        side="SELL",
        remaining=1,
        account="DU123",
    )

    assert accumulated == 1
    assert "spec-deployment:9" in identities
    assert opened_at == new_opened_at


def test_legacy_collector_preserves_multiple_owners_without_selecting_one_for_the_net_position() -> None:
    service = RiskService(RiskServiceSettings())
    first_opened_at = datetime(2026, 8, 24, 3, 20, 11, tzinfo=timezone.utc)

    identities, accumulated, opened_at = service._collect_current_position_strategy_identities(
        items=[
            {
                "id": 7,
                "symbol": "MNQ",
                "side": "SELL",
                "filled_quantity": 1,
                "strategy": "spec-deployment:6",
                "executed_at": "2026-08-24T06:05:12+00:00",
            },
            {
                "id": 6,
                "symbol": "MNQ",
                "side": "SELL",
                "filled_quantity": 1,
                "strategy": "spec-deployment:8",
                "executed_at": "2026-08-24T04:05:03+00:00",
            },
            {
                "id": 5,
                "symbol": "MNQ",
                "side": "SELL",
                "filled_quantity": 1,
                "strategy": "spec-deployment:6",
                "executed_at": first_opened_at.isoformat(),
            },
        ],
        side="SELL",
        remaining=3,
        account=None,
    )

    assert accumulated == 3
    assert identities == {"spec-deployment:6", "spec-deployment:8"}
    assert opened_at == first_opened_at


def _trailing_registry() -> SpecRiskRuntimeRegistry:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-trail",
                "strategyId": "strategy-trail",
                "specHash": "hash-trail",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.trail",
                    "enabled": True,
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "runtime": {"timeframe": "5m"},
                        "layers": {
                            "risk": [
                                {
                                    "ruleId": "hard_stop.atr_multiple",
                                    "type": "hardStop",
                                    "layer": "risk",
                                    "enabled": True,
                                    "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.5, "orderType": "stop_market"},
                                }
                            ],
                            "profit": [
                                {
                                    "ruleId": "take_profit.rr",
                                    "type": "takeProfit",
                                    "layer": "profit",
                                    "enabled": True,
                                    "params": {"rr": 2.0, "orderType": "limit"},
                                },
                                {
                                    "ruleId": "trailing_stop.atr",
                                    "type": "trailingStop",
                                    "layer": "profit",
                                    "enabled": True,
                                    "params": {"activateAtRR": 1, "atrMultiple": 1.25},
                                }
                            ],
                            "state": [],
                        },
                    },
                    "fallbackPolicy": {},
                },
                "metadata": {"deploymentId": 10, "symbolOverride": "MNQ"},
            }
        )
    )
    return registry


@pytest.mark.asyncio
async def test_spec_trailing_ignores_bar_extremes_from_before_position_open() -> None:
    opened_at = datetime(2026, 7, 17, 9, 40, 2, tzinfo=timezone.utc)
    service = RiskService(
        RiskServiceSettings(),
        spec_runtime_registry=_trailing_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    _record, decision, _trace_id = await service._evaluate_spec_exit_decision(
        PositionRiskContext(
            symbol="MNQ",
            quantity=1,
            avg_cost=28706.805,
            market_price=28706.5,
            market_high=29220.0,
            market_low=29186.75,
            market_timestamp=datetime(2026, 7, 16, 22, 0, tzinfo=timezone.utc),
            atr_value=35.30357142857143,
            position_opened_at=opened_at,
        )
    )

    assert decision is not None
    assert decision["action"]["type"] != "EXIT_POSITION"
    assert decision["explanation"]["mfePoints"] == 0
    assert decision["explanation"]["highWatermark"] == pytest.approx(28706.5)


@pytest.mark.asyncio
async def test_spec_trailing_ignores_extremes_when_entry_is_inside_completed_bar() -> None:
    opened_at = datetime(2026, 7, 17, 9, 40, 2, tzinfo=timezone.utc)
    service = RiskService(
        RiskServiceSettings(),
        spec_runtime_registry=_trailing_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    _record, decision, _trace_id = await service._evaluate_spec_exit_decision(
        PositionRiskContext(
            symbol="MNQ",
            quantity=1,
            avg_cost=28706.805,
            market_price=28706.5,
            # These extremes happened in the 09:40:00-09:45:00 bar, before
            # the 09:40:02 fill, and must not seed MFE/trailing state.
            market_high=29220.0,
            market_low=29186.75,
            market_timestamp=datetime(2026, 7, 17, 9, 45, tzinfo=timezone.utc),
            market_bar_start=datetime(2026, 7, 17, 9, 40, tzinfo=timezone.utc),
            market_bar_end=datetime(2026, 7, 17, 9, 45, tzinfo=timezone.utc),
            market_timeframe="5m",
            is_bar_close=True,
            confirmed_timeframes=("5m",),
            atr_value=35.30357142857143,
            position_opened_at=opened_at,
        )
    )

    assert decision is None


@pytest.mark.asyncio
async def test_spec_hard_stop_skips_entire_bar_when_entry_is_inside_completed_bar() -> None:
    opened_at = datetime(2026, 9, 15, 16, 15, 3, tzinfo=timezone.utc)
    service = RiskService(
        RiskServiceSettings(),
        spec_runtime_registry=_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    _record, decision, _trace_id = await service._evaluate_spec_exit_decision(
        PositionRiskContext(
            symbol="MNQ",
            quantity=-1,
            avg_cost=29283.0,
            # This price is beyond the 1.5 * 0.5 ATR stop.  It must not
            # trigger from the 16:15:00-16:15:05 bar because that bar started
            # before the 16:15:03 fill.
            market_price=29284.25,
            market_timestamp=datetime(2026, 9, 15, 16, 15, 5, tzinfo=timezone.utc),
            market_bar_start=datetime(2026, 9, 15, 16, 15, 0, tzinfo=timezone.utc),
            market_bar_end=datetime(2026, 9, 15, 16, 15, 5, tzinfo=timezone.utc),
            market_timeframe="5s",
            is_bar_close=True,
            confirmed_timeframes=("5s",),
            atr_value=0.5,
            position_opened_at=opened_at,
        )
    )

    assert decision is None


@pytest.mark.asyncio
async def test_spec_hard_stop_evaluates_first_fully_post_entry_bar() -> None:
    opened_at = datetime(2026, 9, 15, 16, 15, 3, tzinfo=timezone.utc)
    service = RiskService(
        RiskServiceSettings(),
        spec_runtime_registry=_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    _record, decision, _trace_id = await service._evaluate_spec_exit_decision(
        PositionRiskContext(
            symbol="MNQ",
            quantity=-1,
            avg_cost=29283.0,
            market_price=29284.25,
            market_timestamp=datetime(2026, 9, 15, 16, 15, 10, tzinfo=timezone.utc),
            market_bar_start=datetime(2026, 9, 15, 16, 15, 5, tzinfo=timezone.utc),
            market_bar_end=datetime(2026, 9, 15, 16, 15, 10, tzinfo=timezone.utc),
            market_timeframe="5s",
            is_bar_close=True,
            confirmed_timeframes=("5s",),
            atr_value=0.5,
            position_opened_at=opened_at,
        )
    )

    assert decision is not None
    assert decision["action"]["type"] == "EXIT_POSITION"


@pytest.mark.asyncio
async def test_spec_hard_stop_ignores_market_snapshot_from_before_position_open() -> None:
    opened_at = datetime(2026, 7, 28, 5, 40, 11, tzinfo=timezone.utc)
    service = RiskService(
        RiskServiceSettings(),
        spec_runtime_registry=_fixed_points_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    record, decision, trace_id = await service._evaluate_spec_exit_decision(
        PositionRiskContext(
            symbol="MNQ",
            quantity=-1,
            avg_cost=27891.25,
            market_price=27994.75,
            market_timestamp=datetime(2026, 7, 28, 5, 35, tzinfo=timezone.utc),
            position_opened_at=opened_at,
            market_timeframe="5m",
            is_bar_close=True,
            confirmed_timeframes=("5m",),
        )
    )

    assert record is not None
    assert trace_id is not None
    assert decision is None


def _semantic_take_profit_registry() -> SpecRiskRuntimeRegistry:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-semantic-tp",
                "strategyId": "strategy-semantic-tp",
                "specHash": "hash-semantic-tp",
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.semantic-tp",
                    "enabled": True,
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "runtime": {"timeframe": "5m"},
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
                                    "ruleId": "take_profit.rr",
                                    "type": "takeProfit",
                                    "layer": "profit",
                                    "enabled": True,
                                    "params": {"rr": 2.0},
                                }
                            ],
                            "state": [],
                        },
                    },
                    "fallbackPolicy": {},
                },
                "metadata": {"deploymentId": 11, "symbolOverride": "MNQ"},
            }
        )
    )
    return registry


@pytest.mark.asyncio
async def test_exit_summary_reports_strategy_ee_settings_when_spec_shadows_asset_rule() -> None:
    registry = _trailing_registry()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 2,
                    "avg_cost": 30108.75,
                    "account": "DU123",
                    "local_symbol": "MNQU6",
                    "contract_id": 793356225,
                }
            ]
        }
    )
    await store.update_price({"symbol": "MNQ", "last": 30105.25})
    bars = [
        {
            "timestamp": (
                datetime(2026, 6, 25, 6, 0, tzinfo=timezone.utc)
                + timedelta(minutes=5 * index)
            ).isoformat(),
            "open": 30100.0,
            "high": 30161.75,
            "low": 30100.0,
            "close": 30100.0,
        }
        for index in range(15)
    ]
    await store.update_atr_from_bars("MNQ", bars, source_timeframe="5m", lookback=14)

    service = RiskService(
        RiskServiceSettings(),
        state_store=store,
        spec_runtime_registry=registry,
        spec_ee_state_store=SpecEEStateStore(),
    )
    service.engine.upsert_rule(
        RiskRule(
            id="2",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            stop_loss_offset=1.0,
            take_profit_offset=2.0,
            notes=(
                'exit_config: {"template_id":"3","exit_mode":"atr","atr_timeframe":"5m",'
                '"stop_loss_mode":"atr","take_profit_mode":"atr",'
                '"stop_loss_offset":1.0,"take_profit_offset":2.0}'
            ),
        )
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=10)

    settings = summary["items"][0]["settings"]
    assert settings["rule_id"] == "spec-ee:strategy-trail:strategy_ee"
    assert settings["rule_type"] == "strategy_ee"
    assert settings["exit_mode"] == "strategy_ee"
    assert settings["stop_loss_mode"] == "atr"
    assert settings["stop_loss_offset"] == 1.5
    assert settings["take_profit_mode"] == "rr"
    assert settings["take_profit_offset"] == 2.0
    assert settings["trailing_enabled"] is True
    assert settings["trailing_offset"] == 1.25

    runtime = summary["items"][0]["runtime"]
    assert runtime["atr_value"] == pytest.approx(61.75)
    assert runtime["stop_loss_price"] == pytest.approx(30016.125)
    assert runtime["take_profit_price"] == pytest.approx(30294.0)


@pytest.mark.asyncio
async def test_exit_summary_uses_spec_atr_without_asset_level_atr_rule() -> None:
    registry = _trailing_registry()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -4,
                    "avg_cost": 29_752.25,
                    "account": "DU123",
                    "local_symbol": "MNQU6",
                    "contract_id": 793356225,
                }
            ]
        }
    )
    await store.update_price({"symbol": "MNQ", "last": 29_613.50})
    bars = [
        {
            "timestamp": (
                datetime(2026, 7, 7, 4, 0, tzinfo=timezone.utc)
                + timedelta(minutes=5 * index)
            ).isoformat(),
            "open": 29_610.0,
            "high": 29_638.0,
            "low": 29_610.0,
            "close": 29_620.0,
        }
        for index in range(15)
    ]
    await store.update_atr_from_bars("MNQ", bars, source_timeframe="5m", lookback=14)

    service = RiskService(
        RiskServiceSettings(),
        state_store=store,
        spec_runtime_registry=registry,
        spec_ee_state_store=SpecEEStateStore(),
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=10)

    settings = summary["items"][0]["settings"]
    assert settings["rule_id"] == "spec-ee:strategy-trail:strategy_ee"
    assert settings["stop_loss_mode"] == "atr"
    assert settings["atr_timeframe"] == "5m"
    runtime = summary["items"][0]["runtime"]
    assert runtime["atr_value"] == pytest.approx(28.0)
    assert runtime["stop_loss_price"] == pytest.approx(29_794.25)
    assert runtime["take_profit_price"] == pytest.approx(29_668.25)


@pytest.mark.asyncio
async def test_exit_summary_parses_canonical_take_profit_rr_rule() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -4,
                    "avg_cost": 29_752.25,
                    "account": "DU123",
                }
            ]
        }
    )
    await store.update_price({"symbol": "MNQ", "last": 29_595.00})
    bars = [
        {
            "timestamp": (
                datetime(2026, 7, 7, 4, 0, tzinfo=timezone.utc)
                + timedelta(minutes=5 * index)
            ).isoformat(),
            "open": 29_590.0,
            "high": 29_617.0,
            "low": 29_590.0,
            "close": 29_600.0,
        }
        for index in range(15)
    ]
    await store.update_atr_from_bars("MNQ", bars, source_timeframe="5m", lookback=14)

    service = RiskService(
        RiskServiceSettings(),
        state_store=store,
        spec_runtime_registry=_semantic_take_profit_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=10)

    settings = summary["items"][0]["settings"]
    assert settings["take_profit_mode"] == "rr"
    assert settings["take_profit_offset"] == 2.0
    runtime = summary["items"][0]["runtime"]
    assert runtime["stop_loss_price"] == pytest.approx(29_792.75)
    assert runtime["take_profit_price"] == pytest.approx(29_671.25)


@pytest.mark.asyncio
async def test_exit_summary_computes_missing_take_profit_when_runtime_stop_exists() -> None:
    registry = _semantic_take_profit_registry()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -4,
                    "avg_cost": 29_752.25,
                    "account": "DU123",
                }
            ]
        }
    )
    await store.update_price({"symbol": "MNQ", "last": 29_587.00})
    bars = [
        {
            "timestamp": (
                datetime(2026, 7, 7, 4, 0, tzinfo=timezone.utc)
                + timedelta(minutes=5 * index)
            ).isoformat(),
            "open": 29_587.0,
            "high": 29_614.0,
            "low": 29_587.0,
            "close": 29_595.0,
        }
        for index in range(15)
    ]
    await store.update_atr_from_bars("MNQ", bars, source_timeframe="5m", lookback=14)

    spec_store = SpecEEStateStore()
    record = registry.records_for_symbol("MNQ")[0]
    ee_context = spec_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=-4,
        avg_cost=29_752.25,
        side="short",
    )
    ee_context.risk.current_stop_price = 29_650.50

    service = RiskService(
        RiskServiceSettings(),
        state_store=store,
        spec_runtime_registry=registry,
        spec_ee_state_store=spec_store,
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=10)

    runtime = summary["items"][0]["runtime"]
    assert runtime["stop_loss_price"] == pytest.approx(29_650.50)
    assert runtime["take_profit_price"] == pytest.approx(29_671.25)


@pytest.mark.asyncio
async def test_exit_summary_uses_asset_rule_for_legacy_position_even_with_single_spec_record() -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "strategy": "dom-legacy",
                "strategy_name": "Legacy DOM",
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
    await store.update_price({"symbol": "MNQ", "last": 101})
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    service.engine.upsert_rule(
        RiskRule(
            id="asset-legacy-exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            stop_loss_offset=1.0,
            take_profit_offset=2.0,
            notes=(
                'exit_config: {"strategy_id":"dom-legacy","strategy_name":"Legacy DOM",'
                '"exit_mode":"fixed_rr","stop_loss_mode":"offset",'
                '"take_profit_mode":"rr","stop_loss_offset":1.0,"take_profit_offset":2.0}'
            ),
        )
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=10)

    settings = summary["items"][0]["settings"]
    assert orders.list_calls == 1
    assert settings["rule_id"] == "asset-legacy-exit"
    assert settings["rule_type"] == "strategy_exit"
    assert settings["exit_mode"] == "fixed_rr"
    runtime = summary["items"][0]["runtime"]
    assert runtime["stop_loss_price"] == pytest.approx(101.0)
    assert runtime["take_profit_price"] == pytest.approx(98.0)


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
    assert orders.list_calls == 1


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

    events = await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=102.0,
            atr_value=1.0,
        )
    )

    assert events
    assert events[0].level is RiskEventLevel.INFO
    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.order_source is OrderSource.RISK
    assert submission.strategy == "spec-deployment:8"
    assert submission.metrics_owner_id == "spec-deployment:8"
    assert submission.deployment_id == 8
    assert submission.workflow_id == "wf-179d25a865"
    assert submission.ee_rule_id == "hard_stop.atr_multiple"
    assert submission.side.value == "BUY"
    assert submission.quantity == 1.0
    notes = submission.notes or ""
    assert "Strategy EE hard_stop.atr_multiple requested EXIT_POSITION" in notes
    assert "SHORT market price 102 >= hard stop threshold 101.5" in notes
    assert "entry 100 + snapshot ATR 1 * 1.5 = raw stop 101.5; risk distance 1.5 points" in notes
    assert "breach 0.5 points" in notes
    assert "mode=atr_multiple" in notes
    assert "triggerMode=realtime_price" in notes
    assert "monitorTimeframe=5m" in notes
    assert "runtime context: snapshotATR=1, currentRR=-1.3333, quantity=1" in notes
    assert "strategy_exit_stop_loss" not in (submission.notes or "")
    assert submission.raw_payload is not None
    metadata = submission.raw_payload["metadata"]
    assert metadata["close_position"] is True
    assert metadata["reduce_only"] is True
    assert metadata["metrics_owner_id"] == "spec-deployment:8"
    assert metadata["strategy_id"] == "spec-deployment:8"
    assert metadata["target_price"] == 101.5
    assert metadata["stop_threshold"] == 101.5
    assert metadata["breach_points"] == 0.5
    assert metadata["rule_value"] == 1.5


@pytest.mark.asyncio
async def test_spec_strategy_ee_notes_use_stored_stop_instead_of_current_snapshot_atr(monkeypatch) -> None:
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
        spec_ee_state_store=SpecEEStateStore(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))
    async def refreshed_positions(**_kwargs):
        return (await store.get_position("MNQ"),)
    monkeypatch.setattr(service, "refresh_positions_from_account", refreshed_positions)

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=100.0,
            atr_value=1.0,
        )
    )

    events = await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=102.0,
            atr_value=10.0,
        )
    )

    assert events
    assert events[0].level is RiskEventLevel.INFO
    notes = orders.submissions[-1].notes or ""
    assert "current_stop_crossed" in notes
    assert "SHORT market price 102 >= hard stop threshold 101.5" in notes
    assert "trigger source: active stored stop 101.5 from rule hard_stop.atr_multiple" in notes
    assert "entry 100 + snapshot ATR 10 * 1.5" not in notes
    assert "runtime context: snapshotATR=10" in notes


@pytest.mark.asyncio
async def test_spec_take_profit_limit_replacements_are_throttled() -> None:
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
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(
            spec_take_profit_order_min_interval_seconds=30.0,
            spec_take_profit_order_min_delta=0.25,
        ),
        orders_client=orders,
        state_store=store,
    )
    record = _registry().records_for_symbol("MNQ")[0]
    context = PositionRiskContext(
        symbol="MNQ",
        account="DU123",
        quantity=-1.0,
        avg_cost=100.0,
        market_price=80.0,
        atr_value=10.0,
    )
    initial_decision = {
        "action": {"type": "PLACE_TAKE_PROFIT", "targetPrice": 70.0, "reason": "initial_take_profit"},
        "source": {"ruleId": "take_profit.rr"},
        "explanation": {"currentRR": 2.0, "takeProfitRole": "initial_target"},
    }
    move_decision = {
        "action": {"type": "MOVE_TAKE_PROFIT", "targetPrice": 57.5, "reason": "trail_take_profit"},
        "source": {"ruleId": "trailing_stop.atr"},
        "explanation": {"currentRR": 2.0, "takeProfitRole": "trailing_target"},
    }

    await service._handle_spec_take_profit_decision(
        record=record,
        context=context,
        decision=initial_decision,
        decision_trace_id="dt-tp",
    )
    await service._handle_spec_take_profit_decision(
        record=record,
        context=context,
        decision=move_decision,
        decision_trace_id="dt-tp",
    )

    assert orders.submissions == []
    assert orders.cancellations == []

    key = service._take_profit_target_key(record=record, context=context)
    assert service._take_profit_targets[key].target_price == 70.0
    assert service._take_profit_targets[key].order_id is None
    service._take_profit_targets[key].updated_at = datetime.now(timezone.utc) - timedelta(seconds=31)

    await service._handle_spec_take_profit_decision(
        record=record,
        context=context,
        decision=move_decision,
        decision_trace_id="dt-tp",
    )

    assert orders.cancellations == []
    assert orders.submissions == []
    assert service._take_profit_targets[key].target_price == 57.5
    assert service._take_profit_targets[key].order_id is None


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
    async def refreshed_positions(**_kwargs):
        return (await store.get_position("MNQ"),)
    monkeypatch.setattr(service, "refresh_positions_from_account", refreshed_positions)

    await service.evaluate_position(
        PositionRiskContext(position_opened_at=datetime(2026, 10, 26, tzinfo=timezone.utc), 
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=110.0,
            atr_value=10.0,
        )
    )
    await service.evaluate_position(
        PositionRiskContext(position_opened_at=datetime(2026, 10, 26, tzinfo=timezone.utc), 
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=106.0,
            atr_value=10.0,
        )
    )

    assert len(orders.submissions) == 2
    assert orders.submissions[0].order_type.value == "STP"
    assert orders.cancellations
    submission = orders.submissions[1]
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
                "strategy": "guest-default-context__wf-179d25a865",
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
                "strategy": "guest-default-context__wf-179d25a865",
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
    assert all("time_stop.not_profitable" not in (submission.notes or "") for submission in orders.submissions)


@pytest.mark.asyncio
async def test_spec_position_attribution_is_loaded_before_legacy_exit_evaluation(monkeypatch) -> None:
    registry = _registry()
    registry.register(
        build_spec_runtime_record(
            {
                "workflowId": "wf-other",
                "strategyId": "guest-default-context__wf-other",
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
                "strategy": "guest-default-context__wf-179d25a865",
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
async def test_spec_position_attribution_cache_prevents_repeated_order_polling(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "metrics_owner_id": "spec-deployment:8",
                "strategy": "guest-default-context__wf-179d25a865",
                "deployment_id": 8,
            }
        ]
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        spec_runtime_registry=_registry(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    context = PositionRiskContext(
        symbol="MNQ",
        account="DU123",
        quantity=-1.0,
        avg_cost=100.0,
        market_price=100.5,
    )

    await service.evaluate_position(context)
    await service.evaluate_position(context)

    assert orders.list_calls == 1


@pytest.mark.asyncio
async def test_spec_position_attribution_keeps_confirmed_owner_during_transient_empty_order_page() -> None:
    orders = _OrdersClient([])
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        spec_runtime_registry=_registry(),
    )
    from src.risk_service.state import PositionState

    position = PositionState(
        symbol="MNQ",
        account="DU123",
        quantity=-3.0,
        avg_cost=29_244.445,
        local_symbol="MNQU6",
        contract_id=793_356_225,
    )
    signature = service._spec_position_signature(position)
    service._spec_position_cache[("MNQ", "DU123")] = _SpecPositionManagementCacheEntry(
        identities=("spec-deployment:8",),
        refreshed_at=datetime.now(timezone.utc) - timedelta(minutes=2),
        source="orders",
        opened_at=datetime.now(timezone.utc) - timedelta(minutes=30),
        position_signature=signature,
    )

    await service.refresh_spec_position_management(position)

    cache_entry = service._spec_position_cache[("MNQ", "DU123")]
    assert cache_entry.identities == ("spec-deployment:8",)
    assert cache_entry.opened_at is not None
    matched = service._resolve_spec_exit_record_for_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=-3.0,
            avg_cost=29_244.445,
            local_symbol="MNQU6",
            contract_id=793_356_225,
        ),
        require_attribution=True,
    )
    assert matched is not None
    assert matched.strategy_id == "guest-default-context__wf-179d25a865"


@pytest.mark.asyncio
async def test_changed_position_cannot_retain_previous_owner_without_new_attribution() -> None:
    orders = _OrdersClient([])
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        spec_runtime_registry=_registry(),
    )
    from src.risk_service.state import PositionState

    previous = PositionState(
        symbol="MNQ",
        account="DU123",
        quantity=-1.0,
        avg_cost=100.0,
    )
    service._spec_position_cache[("MNQ", "DU123")] = _SpecPositionManagementCacheEntry(
        identities=("spec-deployment:8",),
        refreshed_at=datetime.now(timezone.utc) - timedelta(minutes=2),
        source="orders",
        position_signature=service._spec_position_signature(previous),
    )
    changed = PositionState(
        symbol="MNQ",
        account="DU123",
        quantity=-2.0,
        avg_cost=101.0,
    )

    await service.refresh_spec_position_management(changed)

    cache_entry = service._spec_position_cache[("MNQ", "DU123")]
    assert cache_entry.identities == ()
    assert cache_entry.position_signature == service._spec_position_signature(changed)


def test_active_atr_timeframe_uses_strategy_ee_without_legacy_exit_rule() -> None:
    service = RiskService(
        RiskServiceSettings(),
        spec_runtime_registry=_trailing_registry(),
    )

    assert service.engine.list_rules() == ()
    assert service.active_atr_timeframe_for_symbol("MNQ") == "5m"


@pytest.mark.asyncio
async def test_flat_account_position_clears_first_owner_attribution() -> None:
    service = RiskService(RiskServiceSettings())
    service._spec_position_cache[("MNQ", "DU123")] = _SpecPositionManagementCacheEntry(
        identities=("spec-deployment:6",),
        refreshed_at=datetime.now(timezone.utc),
        source="orders",
    )

    await service.clear_spec_ee_state_for_flat_symbols(("MNQ",))

    assert ("MNQ", "DU123") not in service._spec_position_cache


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
                "strategy": "guest-default-context__wf-179d25a865",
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
                "strategy": "guest-default-context__wf-179d25a865",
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
                "strategy": "guest-default-context__wf-179d25a865",
                "raw_payload": {
                    "metadata": {
                        "metricsOwnerId": "spec-deployment:8",
                        "deploymentId": 8,
                        "strategyId": "guest-default-context__wf-179d25a865",
                    }
                },
            },
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "filled_quantity": 1,
                "account": None,
                "strategy": "guest-default-context__wf-179d25a865",
                "raw_payload": {
                    "metadata": {
                        "metricsOwnerId": "spec-deployment:8",
                        "deploymentId": 8,
                        "strategyId": "guest-default-context__wf-179d25a865",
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

    assert orders.list_calls == 1
    assert orders.submissions == []


@pytest.mark.asyncio
async def test_spec_time_stop_uses_opened_at_to_compute_holding_bars(monkeypatch) -> None:
    opened_at = datetime.now(timezone.utc) - timedelta(minutes=45)
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 1,
                "account": "DU123",
                "strategy": "strategy-time",
                "deployment_id": 9,
                "executed_at": opened_at.isoformat(),
            }
        ]
    )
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
        spec_runtime_registry=_time_stop_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=99.0,
        )
    )

    assert len(orders.submissions) == 1
    assert "time_stop.not_profitable" in (orders.submissions[0].notes or "")
    metadata = orders.submissions[0].raw_payload["metadata"]
    assert metadata["holding_bars"] >= 8


@pytest.mark.asyncio
async def test_spec_time_stop_refreshes_opened_at_even_when_cache_is_fresh(monkeypatch) -> None:
    old_opened_at = datetime.now(timezone.utc) - timedelta(minutes=45)
    new_opened_at = datetime.now(timezone.utc) - timedelta(seconds=20)
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 1,
                "account": "DU123",
                "strategy": "strategy-time",
                "deployment_id": 9,
                "executed_at": new_opened_at.isoformat(),
            }
        ]
    )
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
        spec_runtime_registry=_time_stop_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    service._spec_position_cache[("MNQ", "DU123")] = _SpecPositionManagementCacheEntry(
        identities=("spec-deployment:9",),
        refreshed_at=datetime.now(timezone.utc),
        source="orders",
        opened_at=old_opened_at,
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=99.0,
        )
    )

    assert orders.list_calls == 1
    cache_entry = service._spec_position_cache[("MNQ", "DU123")]
    assert cache_entry.opened_at is not None
    assert cache_entry.opened_at == new_opened_at
    assert cache_entry.position_signature == ("long", 1.0, 100.0, None, None)


@pytest.mark.asyncio
async def test_spec_time_stop_reads_camel_case_order_opened_at(monkeypatch) -> None:
    old_opened_at = datetime.now(timezone.utc) - timedelta(days=3)
    new_opened_at = datetime.now(timezone.utc) - timedelta(seconds=20)
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filledQuantity": 1,
                "account": "DU123",
                "strategy": "strategy-time",
                "deploymentId": 9,
                "executedAt": new_opened_at.isoformat(),
            }
        ]
    )
    state_store = SpecEEStateStore()
    stale_context = state_store.get_or_create(
        record=_time_stop_registry().records_for_symbol("MNQ")[0],
        symbol="MNQ",
        quantity=1,
        avg_cost=30148.81,
        side="long",
    )
    stale_context.state = "ACTIVE"
    stale_context.state_metrics.holding_bars = 672
    stale_context.state_metrics.holding_seconds = 201600
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        spec_runtime_registry=_time_stop_registry(),
        spec_ee_state_store=state_store,
    )
    service._spec_position_cache[("MNQ", "DU123")] = _SpecPositionManagementCacheEntry(
        identities=("spec-deployment:9",),
        refreshed_at=datetime.now(timezone.utc),
        source="orders",
        opened_at=old_opened_at,
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=30148.81,
            market_price=30140.25,
        )
    )

    assert orders.list_calls == 1
    cache_entry = service._spec_position_cache[("MNQ", "DU123")]
    assert cache_entry.opened_at is not None
    assert cache_entry.opened_at == new_opened_at
    assert cache_entry.position_signature == ("long", 1.0, 30148.81, None, None)


@pytest.mark.asyncio
async def test_spec_time_stop_does_not_use_state_counter_without_opened_at(monkeypatch) -> None:
    orders = _OrdersClient([])
    state_store = SpecEEStateStore()
    registry = _time_stop_registry()
    record = registry.records_for_symbol("MNQ")[0]
    stale_context = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        side="long",
    )
    stale_context.state_metrics.holding_bars = 101
    stale_context.state_metrics.holding_seconds = 30
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        spec_runtime_registry=registry,
        spec_ee_state_store=state_store,
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=99.0,
        )
    )

    assert orders.list_calls == 1
    assert all("time_stop.not_profitable" not in (submission.notes or "") for submission in orders.submissions)
    decision = (await service._evaluate_spec_exit_decision(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=99.0,
        )
    ))[1]
    assert decision is not None
    assert decision["explanation"]["holdingBars"] == 0


@pytest.mark.asyncio
async def test_spec_trailing_stop_reprices_same_broker_order(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 1,
                "account": "DU123",
                "strategy": "strategy-trail",
                "deployment_id": 10,
                "executed_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 100,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_trailing_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=100.0,
            atr_value=10.0,
        )
    )
    (stop_order,) = orders.submissions
    assert stop_order.order_type == OrderType.STOP
    key = next(iter(service._protective_stops))
    assert service._protective_stops[key].stop_price == 85
    assert service._protective_stops[key].order_id == 1

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=120.0,
            atr_value=10.0,
        )
    )

    assert orders.modifications == []
    assert orders.submissions == [stop_order]
    assert service._take_profit_targets == {}
    assert service._protective_stops[key].stop_price == 85
    service._protective_stops[key].updated_at = datetime.now(timezone.utc) - timedelta(seconds=20)

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=120.0,
            atr_value=10.0,
        )
    )

    assert orders.submissions == [stop_order]
    assert [(item["id"], item["stop_price"]) for item in orders.modifications] == [(1, 107.5)]
    assert service._protective_stops[key].stop_price == 107.5
    assert orders.cancellations == []


@pytest.mark.asyncio
async def test_spec_native_stop_throttle_keeps_tighter_ee_stop_for_exit(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 1,
                "account": "DU123",
                "strategy": "strategy-trail",
                "deployment_id": 10,
                "executed_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    positions = await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 100,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_trailing_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    async def refreshed_positions(**_):
        return positions

    monkeypatch.setattr(service, "refresh_positions_from_account", refreshed_positions)

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=100.0,
            atr_value=10.0,
        )
    )
    key = next(iter(service._protective_stops))
    assert service._protective_stops[key].stop_price == 85

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=120.0,
            atr_value=10.0,
        )
    )
    assert service._protective_stops[key].stop_price == 85

    events = await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=107.0,
            atr_value=10.0,
        )
    )

    assert events
    assert [item["id"] for item in orders.cancellations] == [1]
    assert [item.order_type for item in orders.submissions] == [OrderType.STOP, OrderType.MARKET]
    assert orders.submissions[-1].position_effect == "CLOSE"
    assert "current_stop_crossed" in (orders.submissions[-1].notes or "")
    notes = orders.submissions[-1].notes or ""
    assert "LONG market price 107 <= target threshold 107.5" in notes
    assert "trigger source: active stored stop 107.5 from rule trailing_stop.atr" in notes
    assert "entry 100 - snapshot ATR 10 * 1.5" not in notes
    assert "runtime context: snapshotATR=10" in notes


@pytest.mark.asyncio
async def test_spec_native_stop_breach_cancels_protection_before_exit(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 1,
                "account": "DU123",
                "strategy": "strategy-trail",
                "deployment_id": 10,
                "executed_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    positions = await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 100,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_trailing_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    async def refreshed_positions(**_):
        return positions

    monkeypatch.setattr(service, "refresh_positions_from_account", refreshed_positions)

    await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=120.0,
            atr_value=10.0,
        )
    )
    key = next(iter(service._protective_stops))
    service._protective_stops[key].updated_at = datetime.now(timezone.utc) - timedelta(seconds=20)

    events = await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=107.0,
            atr_value=10.0,
        )
    )

    assert events
    assert [item["id"] for item in orders.cancellations] == [1]
    assert [item.order_type for item in orders.submissions] == [OrderType.STOP, OrderType.MARKET]
    assert orders.submissions[-1].side.value == "SELL"
    assert orders.submissions[-1].position_effect == "CLOSE"
    assert "stop_crossed" in (orders.submissions[-1].notes or "")
    trigger_metadata = orders.submissions[-1].raw_payload["metadata"]
    assert trigger_metadata["runtime_exit_trigger_type"] == "exit_engine"
    assert trigger_metadata["runtime_exit_trigger_id"].endswith(":EXIT_POSITION")


@pytest.mark.asyncio
async def test_spec_virtual_futures_take_profit_breach_closes_full_position(monkeypatch) -> None:
    orders = _OrdersClient(
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "filled_quantity": 3,
                "account": "DU123",
                "strategy": "strategy-trail",
                "deployment_id": 10,
                "executed_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )
    store = RiskStateStore(position_epsilon=1e-6)
    positions = await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 3,
                    "avg_cost": 100,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                }
            ]
        }
    )
    service = RiskService(
        RiskServiceSettings(),
        orders_client=orders,
        state_store=store,
        spec_runtime_registry=_trailing_registry(),
        spec_ee_state_store=SpecEEStateStore(),
    )
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _submission: (True, None))

    async def refreshed_positions(**_):
        return positions

    monkeypatch.setattr(service, "refresh_positions_from_account", refreshed_positions)

    context = PositionRiskContext(
        symbol="MNQ",
        account="DU123",
        quantity=3.0,
        avg_cost=100.0,
        market_price=100.0,
        atr_value=10.0,
    )
    await service.evaluate_position(context)
    await service.evaluate_position(context)
    assert service._take_profit_targets
    assert [item.order_type for item in orders.submissions] == [OrderType.STOP]

    events = await service.evaluate_position(
        PositionRiskContext(
            symbol="MNQ",
            account="DU123",
            quantity=3.0,
            avg_cost=100.0,
            market_price=130.0,
            atr_value=10.0,
        )
    )

    assert events
    assert [item["id"] for item in orders.cancellations] == [1]
    assert [item.order_type for item in orders.submissions] == [OrderType.STOP, OrderType.MARKET]
    closing_order = orders.submissions[-1]
    assert closing_order.position_effect == "CLOSE"
    assert closing_order.quantity == 3
    assert closing_order.side.value == "SELL"
    assert "virtual_futures_take_profit_crossed" in (closing_order.notes or "")


def test_spec_protective_order_carries_shadow_runtime_exit_trigger() -> None:
    service = RiskService(RiskServiceSettings())
    record = _registry().records_for_symbol("MNQ")[0]
    submission = service._build_spec_stop_submission(
        record=record,
        context=PositionRiskContext(position_opened_at=datetime(2026, 10, 26, tzinfo=timezone.utc), 
            symbol="MNQ",
            account="DU123",
            quantity=1.0,
            avg_cost=100.0,
            market_price=99.0,
        ),
        decision={
            "action": {
                "type": "PLACE_STOP",
                "targetPrice": 95.0,
                "reason": "protective_stop",
            },
            "source": {"ruleId": "hard_stop.fixed_points"},
            "explanation": {},
        },
        decision_trace_id="dt-protective-stop",
        target_price=95.0,
    )

    trigger_metadata = submission.raw_payload["metadata"]
    assert trigger_metadata["runtime_exit_trigger_type"] == "protective_order"
    assert trigger_metadata["runtime_exit_trigger_id"] == "hard_stop.fixed_points"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stop", "take_profit"])
async def test_protective_submission_timeout_keeps_identity_and_does_not_duplicate(kind):
    from ati_shared_sdk.common.strategy_orders_api import OrdersClientUnavailable
    class LostResponseOrders(_OrdersClient):
        async def submit_order(self, submission):
            self.submissions.append(submission)
            raise OrdersClientUnavailable("accepted but response lost")
    orders = LostResponseOrders()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions({"positions": [{"symbol": "MNQ", "position": 1,
        "avg_cost": 100, "account": "DU123", "sec_type": "STK"}]})
    service = RiskService(RiskServiceSettings(), orders_client=orders, state_store=store,
                          spec_ee_state_store=SpecEEStateStore())
    record = _registry().records_for_symbol("MNQ")[0]
    context = PositionRiskContext(position_opened_at=datetime(2026, 10, 26, tzinfo=timezone.utc), symbol="MNQ", account="DU123", quantity=1,
                                  avg_cost=100, market_price=100)
    decision = {"action": {"type": "PLACE_STOP" if kind == "stop" else "PLACE_TAKE_PROFIT",
                           "targetPrice": 95 if kind == "stop" else 105},
                "source": {"ruleId": "protective.test"}}
    handler = service._handle_spec_stop_decision if kind == "stop" else service._handle_spec_take_profit_decision
    for _ in range(2):
        await handler(record=record, context=context, decision=decision, decision_trace_id="trace")
    assert len(orders.submissions) == 1
    states = service._protective_stops if kind == "stop" else service._take_profit_targets
    state = next(iter(states.values()))
    assert state.client_order_id == orders.submissions[0].client_order_id
    assert state.order_id is None

@pytest.mark.asyncio
@pytest.mark.parametrize("side", [-1, 1])
async def test_full_broker_stop_fill_and_concurrent_partial_exit_never_reverse(monkeypatch, side):
    import asyncio
    class FilledStopOrders(_OrdersClient):
        async def cancel_order(self, **payload):
            self.cancellations.append(payload)
            await asyncio.sleep(0)
            return {"id": 418, "status": "Filled", "filled_quantity": 100, "remaining_quantity": 0}
    orders = FilledStopOrders()
    store = RiskStateStore(position_epsilon=1e-6)
    async def snapshot(quantity):
        await store.update_positions({"positions": [{"symbol": "MNQ", "position": quantity,
            "avg_cost": 100, "account": "DU123", "sec_type": "STK"}]})
    await snapshot(side * 100)
    service = RiskService(RiskServiceSettings(), orders_client=orders, state_store=store,
                          spec_runtime_registry=_registry(), spec_ee_state_store=SpecEEStateStore())
    monkeypatch.setattr(service, "_is_submission_market_open", lambda _: (True, None))
    async def refreshed_positions(**_kwargs):
        return (await store.get_position("MNQ"),)
    monkeypatch.setattr(service, "refresh_positions_from_account", refreshed_positions)
    def context(quantity, price):
        return PositionRiskContext(position_opened_at=datetime(2026, 10, 26, tzinfo=timezone.utc), symbol="MNQ", account="DU123", quantity=quantity,
                                   avg_cost=100, market_price=price, atr_value=1)
    await service.evaluate_position(context(side * 100, 100))
    assert len(orders.submissions) == 1
    assert orders.submissions[0].quantity == 100
    await snapshot(side * 20)  # Broker stop already fully filled; projection lags at partial fill.
    stale_exit = context(side * 20, 100 - side * 2)
    results = await asyncio.gather(service.evaluate_position(stale_exit), service.evaluate_position(stale_exit))
    assert results == [(), ()]
    assert len(orders.submissions) == 1
    assert service._protective_stops

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stop", "take_profit"])
@pytest.mark.parametrize("status, quantity", [("Rejected", 100), ("Submitted", 20)])
async def test_protective_ack_respects_rejection_and_admitted_quantity(kind, status, quantity):
    class AdmissionOrders(_OrdersClient):
        async def submit_order(self, submission):
            self.submissions.append(submission)
            return {"id": 418, "status": status, "quantity": quantity, "filled_quantity": 0}
    orders = AdmissionOrders()
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions({"positions": [{"symbol": "MNQ", "position": 100,
        "avg_cost": 100, "account": "DU123", "sec_type": "STK"}]})
    service = RiskService(RiskServiceSettings(), orders_client=orders, state_store=store,
                          spec_ee_state_store=SpecEEStateStore())
    record = _registry().records_for_symbol("MNQ")[0]
    context = PositionRiskContext(position_opened_at=datetime(2026, 10, 26, tzinfo=timezone.utc), symbol="MNQ", account="DU123", quantity=100,
                                  avg_cost=100, market_price=100)
    decision = {"action": {"type": "PLACE_STOP" if kind == "stop" else "PLACE_TAKE_PROFIT",
                           "targetPrice": 95 if kind == "stop" else 105},
                "source": {"ruleId": "protective.test"}}
    handler = service._handle_spec_stop_decision if kind == "stop" else service._handle_spec_take_profit_decision
    await handler(record=record, context=context, decision=decision, decision_trace_id="trace")
    states = service._protective_stops if kind == "stop" else service._take_profit_targets
    if status == "Rejected":
        assert not states
        await handler(record=record, context=context, decision=decision, decision_trace_id="trace2")
        assert len(orders.submissions) == (1 if kind == 'stop' else 2)
    else:
        assert next(iter(states.values())).quantity == 20

