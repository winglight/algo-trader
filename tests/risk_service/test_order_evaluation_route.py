from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.runtime_parity import canonicalize_runtime_risk_decision_trace
from ati_shared_sdk.common.schemas.unified_runtime import compute_runtime_contract_hash
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from src.risk_service import spec_runtime
from src.risk_service.routes.evaluation import evaluate_order, evaluate_pre_entry
from src.risk_service.schemas import OrderEvaluationPayload, PositionEvaluationPayload, PreEntryEvaluationPayload


class _RiskServiceStub:
    def __init__(self) -> None:
        self.resolve_calls: list[str] = []
        self.evaluate_calls = 0

    async def resolve_current_position(self, symbol: str, **_kwargs) -> float | None:
        self.resolve_calls.append(symbol)
        return 0.0

    async def evaluate_order(self, _context):
        self.evaluate_calls += 1
        raise AssertionError("evaluate_order should not be called while global halt is active")


class _RiskServiceV2Stub:
    def __init__(self, preview_events=(), positions_by_symbol: dict[str, float] | None = None) -> None:
        self.evaluate_calls = 0
        self.preview_calls = 0
        self.preview_events = tuple(preview_events)
        self.positions_by_symbol = dict(positions_by_symbol or {})

    async def resolve_current_position(self, _symbol: str, **_kwargs) -> float | None:
        return 0.0

    async def evaluate_order(self, _context):
        self.evaluate_calls += 1
        raise AssertionError("legacy evaluate_order should not handle v2 spec requests")

    async def preview_order_events(self, _context):
        self.preview_calls += 1
        return self.preview_events

    async def resolve_open_positions_by_symbol(self) -> dict[str, float]:
        return dict(self.positions_by_symbol)


class _SpecRuntimeRegistryStub:
    def __init__(self) -> None:
        self.registered = []

    def register(self, record):
        self.registered.append(record)

    def resolve(self, **_kwargs):
        return None


class _GlobalRuntimeStub:
    async def describe_halt_status(self) -> dict[str, object]:
        return {
            "daily_halt": True,
            "halt_active": True,
            "halt_until": "2026-03-11T00:00:00+00:00",
            "remaining_seconds": 7200,
            "remaining_duration": "2小时",
            "halt_reason_summary": "当日PnL -1200.00 ≤ 阈值 -1000.00",
            "active_reasons": ["当日PnL -1200.00 ≤ 阈值 -1000.00"],
            "thresholds": {
                "max_drawdown_ratio": 0.05,
                "max_loss_streak_trades": 3,
                "consecutive_loss_days_threshold": 2,
                "daily_max_loss": 1000.0,
                "single_trade_max_loss": None,
            },
            "metrics": {
                "drawdown_ratio": 0.01,
                "daily_pnl": -1200.0,
                "loss_streak_trades": 1,
                "loss_streak_days": 0,
            },
            "triggers": {
                "drawdown": False,
                "loss_streak_trades": False,
                "daily_max_loss": True,
                "loss_streak_days": False,
            },
        }


class _GlobalRuntimeWithEquityStub:
    async def describe_halt_status(self) -> dict[str, object]:
        return {
            "daily_halt": False,
            "halt_active": False,
            "halt_until": None,
            "metrics": {"latest_equity": 20_000.0},
        }


def test_position_evaluation_payload_preserves_account_in_context() -> None:
    payload = PositionEvaluationPayload(
        symbol="MNQ",
        account="DU123",
        quantity=1.0,
        avg_cost=30148.81,
        market_price=30140.25,
    )

    context = payload.to_context()

    assert context.account == "DU123"


@pytest.mark.asyncio
async def test_evaluate_order_returns_blocked_response_when_global_halt_active() -> None:
    risk_service = _RiskServiceStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                global_runtime=_GlobalRuntimeStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(symbol="MES", side=OrderSide.BUY, quantity=1.0)

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert response.reason == "risk_global_halt"
    assert len(response.events) == 1
    assert response.events[0].id == "global_halt:daily"
    assert "当前 Broker Adapter 的账户风控已暂停开仓/下单" in response.events[0].message
    assert "当日PnL -1200.00 ≤ 阈值 -1000.00" in response.events[0].message
    assert response.events[0].metrics["event"] == "GLOBAL_TRADING_HALTED"
    assert response.events[0].metrics["remaining_duration"] == "2小时"
    assert response.events[0].metrics["trigger_daily_max_loss"] == 1
    assert risk_service.resolve_calls == ["MES"]
    assert risk_service.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_order_uses_strategy_spec_v2_without_handling_legacy_events() -> None:
    risk_service = _RiskServiceV2Stub()
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=2.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-1",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "fallbackPolicy": {
                "whenRuleUnsupported": "reject_spec",
                "emitAuditEvent": True,
            },
            "rules": {
                "order": [
                    {
                        "ruleId": "max_order_quantity.default",
                        "type": "max_order_quantity",
                        "enabled": True,
                        "params": {"maxQuantity": 1},
                    }
                ],
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert "exceeds max" in str(response.reason)
    assert response.events[0].id == "max_order_quantity.default"
    assert response.events[0].metrics["workflowId"] == "wf-1"
    assert response.events[0].metrics["specHash"] == "hash-1"
    assert response.events[0].metrics["decisionTraceId"] == "dt-1"
    paper_trace = canonicalize_runtime_risk_decision_trace(
        [
            {
                "payload": {
                    "timestamp": "2026-04-27T04:35:00Z",
                    "symbol": "MNQ",
                    "side": "BUY",
                    "quantity": 2.0,
                    "riskDecision": "BLOCK",
                    "reason": response.reason,
                    "events": [
                        event.model_dump(mode="json") for event in response.events
                    ],
                }
            }
        ]
    )
    assert compute_runtime_contract_hash(
        paper_trace
    ) == "eb58ce6f69e198a61f2887bcd9e7642f0ae9d14e1b193c4911b5d503a13ac0e3"
    assert risk_service.preview_calls == 1
    assert risk_service.evaluate_calls == 0
    assert len(registry.registered) == 1


@pytest.mark.asyncio
async def test_evaluate_order_v2_allow_matches_simulation_golden() -> None:
    risk_service = _RiskServiceV2Stub()
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=2.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-allow",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "max_order_quantity.default",
                        "type": "max_order_quantity",
                        "enabled": True,
                        "params": {"maxQuantity": 10},
                    }
                ]
            },
        },
    )

    response = await evaluate_order(payload, request)
    paper_trace = canonicalize_runtime_risk_decision_trace(
        [
            {
                "payload": {
                    "timestamp": "2026-04-27T04:35:00Z",
                    "symbol": "MNQ",
                    "side": "BUY",
                    "quantity": 2.0,
                    "riskDecision": "ALLOW",
                    "events": [
                        event.model_dump(mode="json") for event in response.events
                    ],
                }
            }
        ]
    )

    assert response.permitted is True
    assert response.events == []
    assert compute_runtime_contract_hash(
        paper_trace
    ) == "1e6ff0d6b1298a24e4f7cf77dfd3147994a494bdaa04ab501744830b1d30fc8c"


@pytest.mark.asyncio
async def test_evaluate_order_v2_sizes_from_entry_stop_and_mnq_point_value() -> None:
    risk_service = _RiskServiceV2Stub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=_SpecRuntimeRegistryStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        entryPrice=23_400.0,
        stopPrice=23_360.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "risk.budget",
                        "type": "risk_budget_position_sizing",
                        "enabled": True,
                        "params": {"riskBudget": 200, "maxQuantity": 1},
                    }
                ]
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is True
    assert response.events == []


@pytest.mark.asyncio
async def test_evaluate_order_v2_preserves_smc_metadata_and_structure_reference() -> None:
    risk_service = _RiskServiceV2Stub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=_SpecRuntimeRegistryStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        entryPrice=29_535.25,
        referenceLevels={"structureExtreme": 29_499.25},
        metadata={
            "setupSequence": 88,
            "setupState": "ENTRY_READY",
            "transitionId": "fair_value_gap_ready",
        },
        workflowId="wf-3a49aa0608",
        strategyId="wf-3a49aa0608-v3",
        specHash="a06173cf73f0109e054c89b97ab916e6761c988aee9d67c243b1944a461db45a",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.smc",
            "enabled": True,
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "smc.structure.ready",
                        "type": "feature_predicate_gate",
                        "enabled": True,
                        "params": {
                            "path": "signal.metadata.setupState",
                            "operator": "eq",
                            "value": "ENTRY_READY",
                        },
                    },
                    {
                        "ruleId": "smc.stop.distance",
                        "type": "reference_stop_distance_band",
                        "enabled": True,
                        "params": {
                            "reference": "structureExtreme",
                            "minPoints": 1,
                            "maxPoints": 80,
                        },
                    },
                ],
                "order": [
                    {
                        "ruleId": "smc.risk.budget",
                        "type": "risk_budget_position_sizing",
                        "enabled": True,
                        "params": {
                            "reference": "structureExtreme",
                            "riskBudget": 200,
                            "pointValue": 2,
                            "maxQuantity": 1,
                        },
                    }
                ]
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is True
    assert response.events == []


@pytest.mark.asyncio
async def test_evaluate_order_v2_blocks_smc_predicate_when_metadata_is_missing() -> None:
    risk_service = _RiskServiceV2Stub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=_SpecRuntimeRegistryStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        workflowId="wf-3a49aa0608",
        strategyId="wf-3a49aa0608-v3",
        specHash="hash-smc-missing-metadata",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.smc.missing-metadata",
            "enabled": True,
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "smc.structure.ready",
                        "type": "feature_predicate_gate",
                        "enabled": True,
                        "params": {
                            "path": "signal.metadata.setupState",
                            "operator": "eq",
                            "value": "ENTRY_READY",
                        },
                    }
                ]
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert response.reason == "feature predicate blocked entry"
    assert response.events[0].metrics["left"] is None


@pytest.mark.asyncio
async def test_evaluate_order_v2_sizes_from_latest_account_equity() -> None:
    risk_service = _RiskServiceV2Stub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=_SpecRuntimeRegistryStub(),
                global_runtime=_GlobalRuntimeWithEquityStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=1.0,
        entryPrice=23_400.0,
        stopPrice=23_440.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "risk.budget",
                        "type": "risk_budget_position_sizing",
                        "enabled": True,
                        "params": {"riskPct": 0.01, "maxQuantity": 1},
                    }
                ]
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is True
    assert response.events == []


@pytest.mark.asyncio
async def test_evaluate_order_v2_delegates_order_rules_to_shared_runtime_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_evaluate_runtime_risk_rule(rule, *, scope, signal, **_kwargs):
        calls.append((scope, str(rule["type"])))
        assert signal["symbol"] == "MNQ"
        assert signal["quantity"] == 2.0
        return {
            "ruleId": rule["ruleId"],
            "type": rule["type"],
            "scope": scope,
            "decision": "block",
            "reason": "shared runtime blocked",
            "metrics": {"sharedRuntime": 1},
        }

    monkeypatch.setattr(spec_runtime, "evaluate_runtime_risk_rule", fake_evaluate_runtime_risk_rule)
    risk_service = _RiskServiceV2Stub()
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=2.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "max_order_quantity.default",
                        "type": "max_order_quantity",
                        "enabled": True,
                        "params": {"maxQuantity": 10},
                    }
                ],
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert calls == [("order", "max_order_quantity")]
    assert response.permitted is False
    assert response.reason == "shared runtime blocked"
    assert response.events[0].metrics["sharedRuntime"] == 1


@pytest.mark.asyncio
async def test_evaluate_order_v2_blocks_on_strategy_spec_max_risk_per_trade() -> None:
    risk_service = _RiskServiceV2Stub()
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=1.0,
        entryPrice=30261.75,
        atr=56.1129,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-risk",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "fallbackPolicy": {"whenRuleUnsupported": "reject_spec"},
            "rules": {
                "order": [
                    {
                        "ruleId": "max_risk_per_trade.default",
                        "type": "max_risk_per_trade",
                        "enabled": True,
                        "params": {"maxRiskPerTrade": 100},
                    }
                ],
            },
        },
        exitEngineSpec={
            "schemaVersion": "ee.v2",
            "enabled": True,
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 2},
                        }
                    ]
                }
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert "estimated order risk" in str(response.reason)
    assert response.events[0].id == "max_risk_per_trade.default"
    assert response.events[0].metrics["estimatedRisk"] == pytest.approx(224.4516, rel=1e-4)
    assert response.events[0].metrics["maxRiskPerTrade"] == 100
    assert risk_service.preview_calls == 1
    assert risk_service.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_order_v2_blocks_when_max_open_positions_reached() -> None:
    risk_service = _RiskServiceV2Stub(positions_by_symbol={"MNQ": 1.0})
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-position",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "position": [
                    {
                        "ruleId": "position.max_open",
                        "type": "max_open_positions",
                        "enabled": True,
                        "params": {"maxOpenPositions": 1},
                    }
                ],
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert "reached or exceeds max" in str(response.reason)
    assert response.events[0].id == "position.max_open"
    assert response.events[0].metrics["currentOpenPositions"] == 1
    assert response.events[0].metrics["currentSymbolPosition"] == 1.0
    assert response.events[0].metrics["isReducingExistingPosition"] is False
    assert risk_service.preview_calls == 1
    assert risk_service.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_order_v2_blocks_when_single_asset_position_limit_would_be_exceeded() -> None:
    risk_service = _RiskServiceV2Stub(positions_by_symbol={"MNQ": 1.0})
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=2.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-symbol-position",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "position": [
                    {
                        "ruleId": "position.max_symbol",
                        "type": "max_symbol_position",
                        "enabled": True,
                        "params": {"maxSymbolPosition": 2},
                    }
                ],
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert response.events[0].id == "position.max_symbol"
    assert response.events[0].metrics["currentPosition"] == 1.0
    assert response.events[0].metrics["proposedPosition"] == 3.0


@pytest.mark.asyncio
async def test_evaluate_order_v2_blocks_opposite_entry_against_open_position() -> None:
    risk_service = _RiskServiceV2Stub(positions_by_symbol={"MNQ": 1.0})
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.SELL,
        quantity=1.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-reverse-entry",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "rules": {
                "order": [
                    {
                        "ruleId": "max_order_quantity.default",
                        "type": "max_order_quantity",
                        "enabled": True,
                        "params": {"maxQuantity": 1},
                    }
                ],
            },
        },
        exitEngineSpec={
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.pkg-1",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {"risk": [], "profit": [], "state": []},
            },
            "fallbackPolicy": {"whenRuleUnsupported": "reject_spec"},
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert "opposite to the current long position" in str(response.reason)
    assert response.events[0].id == "risk.spec.reverse_signal_entry_blocked"
    assert response.events[0].metrics["currentSymbolPosition"] == 1.0
    assert response.events[0].metrics["requestedSide"] == "SELL"
    assert response.events[0].metrics["decisionTraceId"] == "dt-reverse-entry"
    assert risk_service.preview_calls == 1
    assert risk_service.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_order_v2_recognizes_cooldown_after_order_rule() -> None:
    risk_service = _RiskServiceV2Stub()
    registry = _SpecRuntimeRegistryStub()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=registry,
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        entryPrice=29620.0,
        workflowId="wf-1",
        strategyId="pkg-1",
        specHash="hash-1",
        decisionTraceId="dt-cooldown",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-1",
            "enabled": True,
            "fallbackPolicy": {"whenRuleUnsupported": "reject_spec"},
            "rules": {
                "order": [
                    {
                        "ruleId": "cooldown_after_order.default",
                        "type": "cooldown_after_order",
                        "enabled": True,
                        "params": {"cooldownSeconds": 300},
                    }
                ],
            },
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is True
    assert response.reason is None
    assert response.events == []
    assert risk_service.preview_calls == 1
    assert risk_service.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_order_v2_blocks_when_legacy_asset_position_limit_fires() -> None:
    legacy_event = RiskEvent(
        rule_id="asset.spy.position",
        symbol="SPY",
        message="Projected position 60.00 exceeds net limit 50.00",
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics={
            "current_position": 50.0,
            "requested_quantity": 10.0,
            "projected_position": 60.0,
        },
        actions=(
            RiskAction(
                action=RiskActionType.BLOCK_ORDER,
                symbol="SPY",
                side=OrderSide.BUY,
                quantity=10.0,
                description="Block order to maintain position limits",
            ),
        ),
    )
    risk_service = _RiskServiceV2Stub(preview_events=(legacy_event,))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=risk_service,
                spec_runtime_registry=_SpecRuntimeRegistryStub(),
            )
        )
    )
    payload = OrderEvaluationPayload(
        symbol="SPY",
        side=OrderSide.BUY,
        quantity=10.0,
        current_position=50.0,
        workflowId="wf-spy",
        strategyId="pkg-spy",
        specHash="hash-spy",
        riskManagementSpec={
            "schemaVersion": "risk.v2",
            "riskSpecId": "risk.pkg-spy",
            "enabled": True,
            "rules": {"order": []},
        },
    )

    response = await evaluate_order(payload, request)

    assert response.permitted is False
    assert response.reason == "Projected position 60.00 exceeds net limit 50.00"
    assert response.events[0].id == "asset.spy.position"
    assert risk_service.preview_calls == 1
    assert risk_service.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_pre_entry_returns_degrade_for_extended_but_aligned_setup() -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=object(),
            )
        )
    )
    payload = PreEntryEvaluationPayload(
        symbol="MNQ",
        side="BUY",
        intendedQty=2.0,
        timestamp="2026-03-11T14:42:00+00:00",
        features={
            "data": {
                "latest": {
                    "close": 103.4,
                    "vwap": 100.0,
                    "atr": 2.0,
                    "adx": 24.0,
                    "hma": 102.9,
                }
            }
        },
        trendFeatures={
            "data": {
                "latest": {
                    "close": 204.0,
                    "hma": 200.0,
                }
            }
        },
        execution={
            "data": {
                "spreadTicks": 1.0,
                "estimatedSlippageTicks": 1.2,
                "liquidityScore": 0.7,
            }
        },
        config={
            "allowThreshold": 0.8,
            "degradeThreshold": 0.55,
            "maxDistanceToVwapAtr": 1.2,
            "degradePositionMultiplier": 0.5,
        },
    )

    response = await evaluate_pre_entry(payload, request)

    assert response.decision == "degrade"
    assert response.direction == "long"
    assert response.effective_qty == 1.0
    assert response.actions["require_limit_order"] is True
    assert response.rule_results["mtf_alignment"] == "pass"


@pytest.mark.asyncio
async def test_evaluate_pre_entry_blocks_missing_htf_when_configured() -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=object(),
            )
        )
    )
    payload = PreEntryEvaluationPayload(
        symbol="MNQ",
        side="BUY",
        intendedQty=1.0,
        timestamp="2026-03-11T14:42:00+00:00",
        features={
            "data": {
                "latest": {
                    "close": 103.4,
                    "vwap": 103.0,
                    "atr": 2.0,
                    "adx": 24.0,
                    "hma": 102.9,
                }
            }
        },
        trendFeatures=None,
        execution={
            "data": {
                "spreadTicks": 1.0,
                "estimatedSlippageTicks": 1.0,
                "liquidityScore": 0.7,
            }
        },
        config={
            "requireMtfAlignment": True,
            "blockOnMissingHtf": True,
            "allowThreshold": 0.8,
            "degradeThreshold": 0.55,
        },
    )

    response = await evaluate_pre_entry(payload, request)

    assert response.decision == "block"
    assert response.rule_results["mtf_alignment"] == "missing"
    assert any("higher-timeframe trend input missing" in reason for reason in response.reasons)


@pytest.mark.asyncio
async def test_evaluate_pre_entry_honors_zero_degrade_position_multiplier() -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                risk_service=object(),
            )
        )
    )
    payload = PreEntryEvaluationPayload(
        symbol="MNQ",
        side="BUY",
        intendedQty=2.0,
        timestamp="2026-03-11T14:42:00+00:00",
        features={
            "data": {
                "latest": {
                    "close": 103.4,
                    "vwap": 100.0,
                    "atr": 2.0,
                    "adx": 24.0,
                    "hma": 102.9,
                }
            }
        },
        trendFeatures={
            "data": {
                "latest": {
                    "close": 204.0,
                    "hma": 200.0,
                }
            }
        },
        execution={
            "data": {
                "spreadTicks": 1.0,
                "estimatedSlippageTicks": 1.2,
                "liquidityScore": 0.7,
            }
        },
        config={
            "allowThreshold": 0.8,
            "degradeThreshold": 0.55,
            "maxDistanceToVwapAtr": 1.2,
            "degradePositionMultiplier": 0,
        },
    )

    response = await evaluate_pre_entry(payload, request)

    assert response.decision == "degrade"
    assert response.effective_qty == 0.0
    assert response.actions["max_position_multiplier"] == 0.0
