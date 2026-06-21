from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from src.common.node_semantics_registry import BUSINESS_NODE_SEMANTICS, WORKFLOW_NODE_TYPES
from src.common.schemas import StrategySpecDocument
from src.common.strategy_semantics import emit_trendtracker_state_machine_signals
from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore
from src.strategy_studio_service.repository import (
    StrategyStudioBindingStore,
    StrategyStudioPresetStore,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkflowRunStore,
)
from src.strategy_studio_service.schemas import (
    _NODE_OUTPUT_CONTRACT_BY_TYPE,
    StrategyStudioBinding,
    StrategyStudioCompatibilityCheckRequest,
    StrategyStudioNodeDebugRunRequest,
    StrategyStudioStrategySpecDeployRequest,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowExecutionProfile,
    StrategyStudioWorkflowFromPresetRequest,
    StrategyStudioWorkflowSummary,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowOutputContract,
    StrategyStudioWorkflowRunRequest,
    StrategyStudioPresetImportRequest,
    StrategyStudioPresetValidateRequest,
    StrategyStudioPreset,
    StrategyStudioSpecDeploymentRecord,
    StrategyStudioWorkflowValidateRequest,
)
from src.strategy_studio_service.service import StrategyStudioService
from src.strategy_studio_service.workflow_engine import (
    StrategyStudioWorkflowEngine,
    WorkflowExecutionContext,
    _atr_series,
    _extract_runtime_signal_rows,
)


def test_workflow_summary_preserves_preset_metadata() -> None:
    summary = StrategyStudioWorkflowSummary(
        workflowId="wf-from-preset",
        name="Generated Workflow",
        tags=[],
        sourceWorkspaceId="guest",
        metadata={"presetId": "trend_coded"},
    )

    assert summary.metadata["presetId"] == "trend_coded"
    assert summary.model_dump(by_alias=True)["metadata"]["presetId"] == "trend_coded"


def test_workflow_list_response_paginates_with_total_metadata() -> None:
    items = [
        StrategyStudioWorkflowSummary(
            workflowId=f"wf-{index}",
            name=f"Workflow {index}",
            tags=[],
            sourceWorkspaceId="guest",
        )
        for index in range(5)
    ]

    response = StrategyStudioService._workflow_list_response(items, page=2, page_size=2)

    assert response.total == 5
    assert response.page == 2
    assert response.page_size == 2
    assert [item.workflow_id for item in response.items] == ["wf-2", "wf-3"]


def test_workflow_list_defaults_to_updated_at_descending(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
        workspace_store=store,
    )
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    older = StrategyStudioWorkflowDefinition(
        workflowId="wf-a-older",
        name="A Older",
        nodes=[],
        edges=[],
    )
    newer = StrategyStudioWorkflowDefinition(
        workflowId="wf-z-newer",
        name="Z Newer",
        nodes=[],
        edges=[],
    )
    workflow_store._items = {
        older.workflow_id: (older, "guest"),
        newer.workflow_id: (newer, "guest"),
    }
    workflow_store._item_updated_at = {
        older.workflow_id: "2026-06-20T12:00:00+00:00",
        newer.workflow_id: "2026-06-21T12:00:00+00:00",
    }

    response = service.list_workflows(source_workspace_id="guest")

    assert [item.workflow_id for item in response.items] == ["wf-z-newer", "wf-a-older"]


def test_workflow_summary_filters_availability_and_name_query() -> None:
    items = [
        StrategyStudioWorkflowSummary(
            workflowId="wf-active-bollinger",
            name="Bollinger squeeze breakout",
            tags=[],
            sourceWorkspaceId="guest",
            status="active",
        ),
        StrategyStudioWorkflowSummary(
            workflowId="wf-archived-bollinger",
            name="Archived Bollinger idea",
            tags=[],
            sourceWorkspaceId="guest",
            status="archived",
        ),
        StrategyStudioWorkflowSummary(
            workflowId="wf-active-trend",
            name="Trend Tracker",
            tags=[],
            sourceWorkspaceId="guest",
            status="active",
        ),
    ]

    available = StrategyStudioService._filter_workflow_summaries(
        items,
        source_workspace_id="guest",
        availability="available",
        query="bollinger",
    )
    all_matches = StrategyStudioService._filter_workflow_summaries(
        items,
        source_workspace_id="guest",
        availability="all",
        query="bollinger",
    )

    assert [item.workflow_id for item in available] == ["wf-active-bollinger"]
    assert [item.workflow_id for item in all_matches] == ["wf-active-bollinger", "wf-archived-bollinger"]


def test_preset_summary_filters_availability_and_name_query() -> None:
    from src.strategy_studio_service.schemas import StrategyStudioPresetSummary

    items = [
        StrategyStudioPresetSummary(
            presetId="preset-active-bollinger",
            name="Bollinger squeeze preset",
            status="active",
            tags=[],
        ),
        StrategyStudioPresetSummary(
            presetId="preset-archived-bollinger",
            name="Archived Bollinger preset",
            status="archived",
            tags=[],
        ),
        StrategyStudioPresetSummary(
            presetId="preset-active-trend",
            name="Trend tracker preset",
            status="active",
            tags=[],
        ),
    ]

    available = StrategyStudioService._filter_preset_summaries(
        items,
        availability="available",
        query="bollinger",
    )
    all_matches = StrategyStudioService._filter_preset_summaries(
        items,
        availability="all",
        query="bollinger",
    )

    assert [item.preset_id for item in available] == ["preset-active-bollinger"]
    assert [item.preset_id for item in all_matches] == ["preset-active-bollinger", "preset-archived-bollinger"]


def test_publishable_workflow_must_output_trade_signal_batch() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-publishable-decision-only",
        name="Decision Only Publishable",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Coded Decision",
                config={"sourceCode": "def generate_signals(context):\n    return []\n"},
            )
        ],
        outputNodeId="decision",
        outputContract=StrategyStudioWorkflowOutputContract(type="trade_signal_batch", publishable=True),
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(
        item.severity == "error"
        and item.path == "outputNodeId"
        and "trade_signal_batch" in item.message
        and "decision.coded_signal" in item.message
        for item in issues
    )


def _build_bars(count: int = 720) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        if index < count - 120:
            price += 0.05
        else:
            price += 0.4
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price - 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + (index % 15) * 20,
            }
        )
    return bars


def _build_bars_from(start: datetime, count: int) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        price += 0.1
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price - 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + index,
            }
        )
    return bars


def test_intraday_atr_ignores_cross_session_timestamp_gap() -> None:
    start = datetime(2026, 6, 10, 14, 0, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    for index in range(14):
        timestamp = start + timedelta(minutes=5 * index)
        close = 100.0 + index
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
            }
        )
    gap_timestamp = datetime(2026, 6, 11, 14, 0, tzinfo=UTC)
    bars.append(
        {
            "timestamp": gap_timestamp.isoformat(),
            "high": 505.0,
            "low": 495.0,
            "close": 500.0,
        }
    )

    atr = _atr_series(
        [float(item["high"]) for item in bars],
        [float(item["low"]) for item in bars],
        [float(item["close"]) for item in bars],
        14,
        timestamps=[item["timestamp"] for item in bars],
    )

    assert atr[-1] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_indicator_pack_sorts_bars_before_calculating_atr() -> None:
    start = datetime(2026, 6, 10, 14, 0, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    for index in range(20):
        timestamp = start + timedelta(minutes=5 * index)
        close = 100.0 + index
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "symbol": "MNQ",
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
            }
        )
    reversed_bars = list(reversed(bars))
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="features_5m",
        type="feature.indicator_pack",
        title="5m Features",
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="ATR Sort Test",
        nodes=[node],
    )

    output = await engine._execute_indicator_pack(  # noqa: SLF001
        node,
        {"bars": reversed_bars},
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    latest = output["data"]["latest"]
    assert latest["timestamp"] == bars[-1]["time"]
    assert latest["close"] == pytest.approx(119.0)
    assert latest["atr"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_runtime_risk_rule_node_blocks_decision_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="max_qty",
        type="risk.runtime_rule",
        title="Max Quantity",
        config={"scope": "order", "type": "max_order_quantity", "params": {"maxQuantity": 1}},
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-runtime-risk", name="Runtime Risk", nodes=[node])

    output = await engine._execute_runtime_risk_rule(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {"symbol": "MNQ", "action": "BUY", "quantity": 2, "timestamp": "2026-04-27T14:40:00+00:00"},
            }
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"] == "HOLD"
    assert output["data"]["blockedAction"] == "BUY"
    assert output["data"]["preEntryRisk"]["decision"] == "block"
    assert output["data"]["preEntryRisk"]["metrics"]["quantity"] == pytest.approx(2)
    assert output["meta"]["runtimeRiskDecision"] == "block"


@pytest.mark.asyncio
async def test_runtime_risk_rule_node_degrades_decision_quantity_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="risk_score",
        type="risk.runtime_rule",
        title="Risk Score",
        config={
            "scope": "position",
            "type": "reduce_on_risk_score",
            "params": {"degradeThreshold": 0.7, "blockThreshold": 0.95, "degradePositionMultiplier": 0.25},
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-runtime-risk", name="Runtime Risk", nodes=[node])

    output = await engine._execute_runtime_risk_rule(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {"symbol": "MNQ", "action": "BUY", "quantity": 4},
            },
            "context": {"riskScore": 0.8},
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"] == "BUY"
    assert output["data"]["quantity"] == pytest.approx(1)
    assert output["data"]["effectiveQuantity"] == pytest.approx(1)
    assert output["data"]["quantityMultiplier"] == pytest.approx(0.25)
    assert output["data"]["preEntryRisk"]["decision"] == "degrade"
    assert output["meta"]["runtimeRiskDecision"] == "degrade"


@pytest.mark.asyncio
async def test_runtime_risk_rule_node_supports_order_execution_guard_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="slippage",
        type="risk.runtime_rule",
        title="Slippage",
        config={"scope": "order", "type": "slippage_guard", "params": {"maxSlippageTicks": 2}},
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-runtime-risk", name="Runtime Risk", nodes=[node])

    output = await engine._execute_runtime_risk_rule(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {"symbol": "MNQ", "action": "BUY", "quantity": 1, "estimatedSlippageTicks": 3},
            }
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"] == "HOLD"
    assert output["data"]["preEntryRisk"]["decision"] == "block"
    assert output["data"]["preEntryRisk"]["metrics"]["slippageTicks"] == pytest.approx(3)


@pytest.mark.asyncio
async def test_exit_ee_rule_node_exits_on_hard_stop_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="hard_stop",
        type="exit.ee_rule",
        title="Hard Stop",
        config={
            "ruleId": "hard_stop.fixed_points",
            "layer": "risk",
            "type": "hardStop",
            "params": {"value": 5, "orderType": "STP"},
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-ee-rule", name="EE Rule", nodes=[node])

    output = await engine._execute_exit_ee_rule(  # noqa: SLF001
        node,
        {
            "position": {"symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 100},
            "market": {"price": 94, "timestamp": "2026-04-27T14:40:00+00:00"},
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["type"] == "exit_decision"
    assert output["data"]["action"]["type"] == "EXIT_POSITION"
    assert output["data"]["action"]["targetPrice"] == pytest.approx(95)
    assert output["data"]["source"]["ruleId"] == "hard_stop.fixed_points"
    assert output["meta"]["ruleId"] == "hard_stop.fixed_points"


@pytest.mark.asyncio
async def test_exit_ee_rule_node_exits_on_take_profit_rr_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="take_profit",
        type="exit.ee_rule",
        title="Take Profit",
        config={
            "ruleId": "take_profit.rr",
            "layer": "profit",
            "type": "takeProfit",
            "params": {"rr": 2.0, "orderType": "LMT"},
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-ee-rule", name="EE Rule", nodes=[node])

    output = await engine._execute_exit_ee_rule(  # noqa: SLF001
        node,
        {
            "position": {"symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 100},
            "risk": {"initialRiskPoints": 5},
            "market": {"price": 111, "timestamp": "2026-04-27T14:40:00+00:00"},
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"]["type"] == "EXIT_POSITION"
    assert output["data"]["action"]["targetPrice"] == pytest.approx(110)
    assert output["data"]["source"]["ruleId"] == "take_profit.rr"


@pytest.mark.asyncio
async def test_exit_ee_rule_node_requires_node_rule_identity() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="bad_exit",
        type="exit.ee_rule",
        title="Bad Exit",
        config={"ruleId": "hard_stop.fixed_points", "params": {"value": 5}},
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-ee-rule", name="EE Rule", nodes=[node])

    with pytest.raises(RuntimeError, match="ruleId`, `layer`, and `type"):
        await engine._execute_exit_ee_rule(  # noqa: SLF001
            node,
            {
                "position": {"symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 100},
                "market": {"price": 94},
            },
            WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
        )


@pytest.mark.asyncio
async def test_market_bars_source_sorts_inline_bars_before_slicing_lookback() -> None:
    bars = _build_bars_from(datetime(2026, 6, 10, 14, 0, tzinfo=UTC), 60)
    reversed_bars = list(reversed(bars))
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="bars_5m",
        type="source.market_bars",
        title="5m Bars",
        config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="Bars Sort Test",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(workflow=workflow, inputs={"bars": reversed_bars}, variables={}),
    )

    assert len(output["bars"]) == 50
    assert output["bars"][0]["timestamp"] == bars[10]["timestamp"]
    assert output["bars"][-1]["timestamp"] == bars[-1]["timestamp"]


@pytest.mark.asyncio
async def test_market_bars_backtest_inline_bars_keep_full_window() -> None:
    bars = _build_bars_from(datetime(2020, 6, 1, 8, 0, tzinfo=UTC), 120)
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="market_bars",
        type="input.market_bars",
        title="Market Bars",
        config={"symbol": "SPY", "timeframe": "1h", "lookbackBars": 50},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-backtest-bars",
        name="Backtest Bars",
        executionProfile={"symbol": "SPY", "timeframe": "1h"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(workflow=workflow, inputs={"bars": bars}, variables={"runtimeMode": "backtest"}),
    )

    assert len(output["bars"]) == 120
    assert output["bars"][0]["timestamp"] == bars[0]["timestamp"]
    assert output["bars"][-1]["timestamp"] == bars[-1]["timestamp"]
    assert output["effectiveBars"] == 120


def _build_downtrend_bars(count: int = 720) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        if index < count - 120:
            price -= 0.05
        else:
            price -= 0.4
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price + 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + (index % 15) * 20,
            }
        )
    return bars


def _bars_through_latest_trendtracker_signal(
    bars: list[dict[str, object]],
    config: dict[str, object],
) -> list[dict[str, object]]:
    emitted = emit_trendtracker_state_machine_signals(bars, config, symbol="MNQ")
    assert emitted
    latest_index = int(emitted[-1]["barIndex"])
    return bars[: latest_index + 1]


class _WorkflowMarketDataClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        return type(
            "Response",
            (),
            {
                "items": [
                    type(
                        "Bar",
                        (),
                        {
                            "model_dump": lambda self, mode="json": {
                                "timestamp": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
                                "open": 1.0,
                                "high": 2.0,
                                "low": 1.0,
                                "close": 1.5,
                                "volume": 10.0,
                            }
                        },
                    )()
                ]
            },
        )()


class _WorkflowBulkMarketDataClient:
    def __init__(self, bars: list[dict[str, object]]) -> None:
        self.bars = list(bars)
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in self.bars]},
        )()


class _WorkflowSourceAwareMarketDataClient:
    def __init__(
        self,
        *,
        cache_bars: list[dict[str, object]],
        historical_bars: list[dict[str, object]],
    ) -> None:
        self.cache_bars = list(cache_bars)
        self.historical_bars = list(historical_bars)
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        rows = self.cache_bars if kwargs.get("source") == "cache" else self.historical_bars

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in rows]},
        )()


class _WorkflowPagedMarketDataClient:
    def __init__(
        self,
        *,
        current_session_bars: list[dict[str, object]],
        previous_session_bars: list[dict[str, object]],
        current_session_start: datetime,
    ) -> None:
        self.current_session_bars = list(current_session_bars)
        self.previous_session_bars = list(previous_session_bars)
        self.current_session_start = current_session_start
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        end = kwargs.get("end")
        if kwargs.get("source") == "cache":
            rows = self.current_session_bars
        elif isinstance(end, datetime) and end < self.current_session_start:
            rows = self.previous_session_bars
        else:
            rows = self.current_session_bars

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in rows]},
        )()


class _WorkflowSparsePagedMarketDataClient:
    def __init__(
        self,
        *,
        current_session_bars: list[dict[str, object]],
        previous_session_bars: list[dict[str, object]],
        empty_pages_before_previous: int,
    ) -> None:
        self.current_session_bars = list(current_session_bars)
        self.previous_session_bars = list(previous_session_bars)
        self.empty_pages_before_previous = empty_pages_before_previous
        self.calls: list[dict[str, object]] = []
        self._historical_pages = 0

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        if kwargs.get("source") == "cache":
            rows: list[dict[str, object]] = []
        else:
            self._historical_pages += 1
            if self._historical_pages == 1:
                rows = self.current_session_bars
            elif self._historical_pages <= self.empty_pages_before_previous + 1:
                rows = []
            else:
                rows = self.previous_session_bars

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in rows]},
        )()


@pytest.mark.asyncio
async def test_market_bars_node_reads_market_data_history_cache() -> None:
    market_data_client = _WorkflowMarketDataClient()
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)

    await engine._load_bars_from_api(
        symbol="MNQ",
        timeframe="5m",
        start=datetime(2026, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 1, 1, tzinfo=UTC),
    )

    assert market_data_client.calls
    assert market_data_client.calls[0]["source"] == "cache"
    assert market_data_client.calls[0]["schedule_backfill"] is False


@pytest.mark.asyncio
async def test_market_bars_node_refills_short_history_cache_from_historical_source() -> None:
    market_data_client = _WorkflowSourceAwareMarketDataClient(
        cache_bars=_build_bars(10),
        historical_bars=_build_bars(80),
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    engine._get_local_bar_provider = lambda: None  # type: ignore[method-assign]
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-history-cache-refill",
        name="History Cache Refill",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={"strategyType": "combined_rsi_pivot_reversal"},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="decision",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="decision",
    )

    run = await engine.run(workflow)

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    assert run.status == "completed"
    assert [call.get("source") for call in market_data_client.calls] == ["cache", "ib"]
    assert bars_run.output["source"] == "market_data_service"
    assert bars_run.output["stats"]["rows"] == 63


@pytest.mark.asyncio
async def test_market_bars_node_pages_previous_sessions_until_required_bars() -> None:
    current_session_start = datetime(2026, 6, 7, 22, 0, tzinfo=UTC)
    market_data_client = _WorkflowPagedMarketDataClient(
        current_session_bars=_build_bars_from(current_session_start, 71),
        previous_session_bars=_build_bars_from(datetime(2026, 6, 5, 13, 30, tzinfo=UTC), 90),
        current_session_start=current_session_start,
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-previous-session-refill",
        name="Previous Session Refill",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 75},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 50, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={"strategyType": "combined_rsi_pivot_reversal"},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="decision",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="decision",
    )

    run = await engine.run(workflow)

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    assert run.status == "completed"
    assert [call.get("source") for call in market_data_client.calls] == ["cache", "ib", "ib"]
    assert bars_run.output["source"] == "market_data_service"
    assert bars_run.output["stats"]["rows"] == 150


@pytest.mark.asyncio
async def test_market_bars_node_keeps_paging_across_empty_historical_windows() -> None:
    market_data_client = _WorkflowSparsePagedMarketDataClient(
        current_session_bars=_build_bars_from(datetime(2026, 6, 7, 22, 0, tzinfo=UTC), 93),
        previous_session_bars=_build_bars_from(datetime(2026, 6, 5, 13, 30, tzinfo=UTC), 90),
        empty_pages_before_previous=6,
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    engine._get_local_bar_provider = lambda: None  # type: ignore[method-assign]
    result = await engine._load_required_bars_from_api(
        symbol="MNQ",
        timeframe="5m",
        start=datetime(2026, 6, 7, 18, 0, tzinfo=UTC),
        end=datetime(2026, 6, 8, 5, 45, tzinfo=UTC),
        required_lookback=150,
        interval_seconds=300,
        source="ib",
    )

    assert len(result) == 183
    assert [call.get("source") for call in market_data_client.calls] == ["ib"] * 8


@pytest.mark.asyncio
async def test_market_bars_node_refills_insufficient_inline_bars_for_trendtracker() -> None:
    market_data_client = _WorkflowBulkMarketDataClient(_build_bars(100))
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker-inline-refill",
        name="TrendTracker Inline Refill",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 30, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={"strategyType": "trendtracker_2_pro"},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="decision",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="decision",
    )

    run = await engine.run(workflow, inputs={"bars": _build_bars(13)})

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    decision_run = next(item for item in run.node_runs if item.node_id == "decision")
    assert run.status == "completed"
    assert market_data_client.calls
    assert bars_run.output["source"] == "market_data_service"
    assert bars_run.output["stats"]["rows"] == 90
    assert decision_run.output["data"]["reason"] != "trendtracker_insufficient_bars"


@pytest.mark.asyncio
async def test_validate_default_trend_tracker_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace()

    response = service.validate_workflow(
        StrategyStudioWorkflowValidateRequest(
            workspace=workspace,
            workflowId="trend-tracker-v1",
        )
    )

    assert response.workflow_id == "trend-tracker-v1"
    assert response.ok is True
    assert not [item for item in response.issues if item.severity == "error"]
    bindings = service.resolve_workflow_bindings("trend-tracker-v1")
    assert bindings.items
    trend_binding = next(item for item in bindings.items if item["nodeId"] == "trend-tracker")
    assert trend_binding["inputs"][0]["sourceType"] == "edge"
    registry = service.get_node_registry()
    node_types = {item.node_type for item in registry.items}
    assert "source.market_bars" in node_types
    assert "feature.indicator_pack" in node_types
    assert "decision.signal_rule_engine" in node_types
    assert "execution.trade_signal_batch" in node_types
    assert "source.account_positions" in node_types
    assert "risk.trend_guardrails" in node_types
    assert "risk.runtime_rule" in node_types
    assert "risk.volatility_range_gate" in node_types
    assert "exit.ee_rule" in node_types
    bars_definition = next(item for item in registry.items if item.node_type == "source.market_bars")
    assert bars_definition.output_contract["primaryFromPath"] == "$.data.bars"
    assert "$.data.bars" in bars_definition.output_contract["compatibleFromPaths"]
    trade_plan_definition = next(item for item in registry.items if item.node_type == "signal.trade_plan")
    assert trade_plan_definition.input_contracts["strategy"]["preferredFromPaths"] == ["$"]
    assert "$.data" in trade_plan_definition.input_contracts["strategy"]["acceptedFromPaths"]
    runtime_rule_definition = next(item for item in registry.items if item.node_type == "risk.runtime_rule")
    assert runtime_rule_definition.output_contract["objectType"] == "decision_result"
    assert runtime_rule_definition.input_contracts["decision"]["preferredFromPaths"] == ["$"]
    assert runtime_rule_definition.input_contracts["context"]["acceptedFromPaths"] == ["$.data", "$"]
    exit_rule_definition = next(item for item in registry.items if item.node_type == "exit.ee_rule")
    assert exit_rule_definition.output_contract["objectType"] == "exit_decision"
    assert exit_rule_definition.input_contracts["position"]["acceptedFromPaths"] == ["$.data", "$"]
    assert exit_rule_definition.input_contracts["signal"]["expectedObjectTypes"] == ["decision_result", "trade_signal"]
    trend_guardrails_definition = next(item for item in registry.items if item.node_type == "risk.trend_guardrails")
    assert "trendFeatures" in trend_guardrails_definition.optional_input_keys
    assert trend_guardrails_definition.input_contracts["trendFeatures"]["allowMultiple"] is True
    assert trend_guardrails_definition.input_contracts["trendFeaturesList"]["allowMultiple"] is True


def test_runtime_and_exit_rule_nodes_validate_with_backend_registry_contracts() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-runtime-exit-nodes",
        name="Runtime And Exit Nodes",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 100},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 21, "rsiLen": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={"strategyType": "generic"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="runtime_risk",
                type="risk.runtime_rule",
                title="Runtime Risk",
                config={"scope": "order", "type": "slippage_guard", "params": {"maxSlippageTicks": 1}},
            ),
            StrategyStudioWorkflowNode(
                nodeId="position",
                type="source.account_positions",
                title="Position",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="quote",
                type="source.market_quote",
                title="Quote",
                config={"symbol": "MNQ"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="exit_rule",
                type="exit.ee_rule",
                title="Exit Rule",
                config={
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "params": {"value": 5},
                },
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="decision", toNodeId="runtime_risk", toInputKey="decision", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="position", toNodeId="exit_rule", toInputKey="position", fromPath="$.data"),
            StrategyStudioWorkflowEdge(fromNodeId="quote", toNodeId="exit_rule", toInputKey="market", fromPath="$.data"),
            StrategyStudioWorkflowEdge(fromNodeId="runtime_risk", toNodeId="exit_rule", toInputKey="signal", fromPath="$.data"),
        ],
        outputNodeId="exit_rule",
    )

    issues = engine.validate(workflow)

    assert not [item for item in issues if item.severity == "error"]


def test_workflow_validation_rejects_unknown_and_duplicate_disallowed_inputs() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-invalid-input-contract",
        name="Invalid Input Contract",
        nodes=[
            StrategyStudioWorkflowNode(nodeId="bars", type="source.market_bars", title="Bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            StrategyStudioWorkflowNode(nodeId="features_a", type="feature.indicator_pack", title="Features A", config={}),
            StrategyStudioWorkflowNode(nodeId="features_b", type="feature.indicator_pack", title="Features B", config={}),
            StrategyStudioWorkflowNode(nodeId="decision", type="decision.signal_rule_engine", title="Decision", config={}),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features_a", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features_b", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features_a", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="features_b", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="decision", toInputKey="unknown", fromPath="$.data.bars"),
        ],
        outputNodeId="decision",
    )

    issues = engine.validate(workflow)

    assert any(item.path == "edges[4].toInputKey" and "unsupported input `unknown`" in item.message for item in issues)
    assert any(item.path == "nodes[3].inputs.features" and "does not allow multiple" in item.message for item in issues)


def test_workflow_node_semantics_registry_matches_backend_node_registry() -> None:
    engine = StrategyStudioWorkflowEngine()
    backend_node_types = {item.node_type for item in engine.list_node_definitions()}
    contract_node_types = set(_NODE_OUTPUT_CONTRACT_BY_TYPE)
    executor_node_types = set(engine._executors)  # noqa: SLF001

    assert WORKFLOW_NODE_TYPES <= backend_node_types
    assert WORKFLOW_NODE_TYPES <= contract_node_types
    assert WORKFLOW_NODE_TYPES <= executor_node_types


def test_service_node_registry_exposes_all_business_nodes_for_studio_palette(tmp_path) -> None:
    service = StrategyStudioService(
        workspace_store=StrategyStudioWorkspaceStore(tmp_path / "workspace.json"),
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    registry = service.get_node_registry()
    definitions = {item.node_type: item for item in registry.items}

    assert set(BUSINESS_NODE_SEMANTICS) <= set(definitions)
    for node_type in BUSINESS_NODE_SEMANTICS:
        definition = definitions[node_type]
        assert definition.config_schema is not None
        assert definition.input_contracts is not None
        assert definition.output_contract is not None
        assert definition.output_contract["objectType"] == _NODE_OUTPUT_CONTRACT_BY_TYPE[node_type]


@pytest.mark.asyncio
async def test_strategy_spec_draft_and_summary_preserve_business_node_graph(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-business-node-spec",
            "name": "Business Node Spec",
            "executionProfile": {"symbol": "MNQ", "timeframe": "5m", "duration": "1d"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                },
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {"hmaLen": 21, "rsiLen": 14},
                },
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {"strategyType": "trendtracker_2_1_pro", "directionFilter": "long_only"},
                },
                {
                    "nodeId": "volatility_gate",
                    "type": "risk.volatility_range_gate",
                    "title": "Volatility Gate",
                    "config": {"atrLen": 14, "rangeLookback": 12, "minAtrPoints": 1.25},
                },
                {
                    "nodeId": "runtime_risk",
                    "type": "risk.runtime_rule",
                    "title": "Runtime Risk",
                    "config": {"scope": "order", "type": "slippage_guard", "params": {"maxSlippageTicks": 1}},
                },
                {"nodeId": "position", "type": "source.account_positions", "title": "Position", "config": {}},
                {"nodeId": "quote", "type": "source.market_quote", "title": "Quote", "config": {"symbol": "MNQ"}},
                {
                    "nodeId": "exit_rule",
                    "type": "exit.ee_rule",
                    "title": "Exit Rule",
                    "config": {
                        "ruleId": "hard_stop.fixed_points",
                        "layer": "risk",
                        "type": "hardStop",
                        "params": {"value": 5},
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "volatility_gate", "toInputKey": "decision", "fromPath": "$"},
                {"fromNodeId": "features", "toNodeId": "volatility_gate", "toInputKey": "features", "fromPath": "$"},
                {
                    "fromNodeId": "volatility_gate",
                    "toNodeId": "runtime_risk",
                    "toInputKey": "decision",
                    "fromPath": "$",
                },
                {"fromNodeId": "position", "toNodeId": "exit_rule", "toInputKey": "position", "fromPath": "$.data"},
                {"fromNodeId": "quote", "toNodeId": "exit_rule", "toInputKey": "market", "fromPath": "$.data"},
                {"fromNodeId": "runtime_risk", "toNodeId": "exit_rule", "toInputKey": "signal", "fromPath": "$.data"},
            ],
            "outputNodeId": "exit_rule",
        }
    )
    workspace = store.get_workspace()
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    store._workspaces[workspace.workspace_id] = workspace  # noqa: SLF001

    draft = service.build_strategy_draft()
    strategy_spec = next(
        item["value"]
        for item in draft.strategy_payload["parameters"]
        if item["name"] == "strategy_spec"
    )
    stage_graph = strategy_spec["stageGraphSpec"]
    nodes = {item["nodeId"]: item for item in stage_graph["nodes"]}
    edges = {
        (item["fromNodeId"], item["toNodeId"], item["toInputKey"], item.get("fromPath"))
        for item in stage_graph["edges"]
    }

    assert nodes["volatility_gate"]["type"] == "risk.volatility_range_gate"
    assert nodes["volatility_gate"]["config"]["minAtrPoints"] == 1.25
    assert nodes["runtime_risk"]["type"] == "risk.runtime_rule"
    assert nodes["runtime_risk"]["config"]["params"]["maxSlippageTicks"] == 1
    assert nodes["exit_rule"]["type"] == "exit.ee_rule"
    assert nodes["exit_rule"]["config"]["ruleId"] == "hard_stop.fixed_points"
    assert ("volatility_gate", "runtime_risk", "decision", "$") in edges
    assert ("runtime_risk", "exit_rule", "signal", "$.data") in edges
    assert stage_graph["outputNodeId"] == "exit_rule"

    summary = service.get_strategy_spec_summary(workflow_id=workflow.workflow_id)
    summary_nodes = {item.node_id: item for item in summary.nodes}
    assert summary.mappings["specNodeCount"] == len(workflow.nodes)
    assert summary_nodes["volatility_gate"].node_type == "risk.volatility_range_gate"
    assert summary_nodes["runtime_risk"].output_object_type == "decision_result"
    assert summary_nodes["exit_rule"].output_object_type == "exit_decision"


@pytest.mark.asyncio
async def test_volatility_range_gate_blocks_low_volatility_compression() -> None:
    engine = StrategyStudioWorkflowEngine()
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = [
        {
            "timestamp": start + timedelta(minutes=5 * index),
            "open": 100.0 + index * 0.02,
            "high": 100.2 + index * 0.02,
            "low": 99.9 + index * 0.02,
            "close": 100.05 + index * 0.02,
            "volume": 1000,
        }
        for index in range(30)
    ]
    node = StrategyStudioWorkflowNode(
        nodeId="volatility_gate",
        type="risk.volatility_range_gate",
        title="Volatility Gate",
        config={
            "atrLen": 14,
            "rangeLookback": 12,
            "minAtrPoints": 1,
            "minRangePoints": 5,
            "minRangeAtr": 2.2,
            "minBodyAtrRatio": 0.18,
            "minDirectionalEfficiency": 0.32,
        },
    )

    result = await engine._execute_volatility_range_gate(  # type: ignore[arg-type]
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {
                    "action": "BUY",
                    "symbol": "MNQ",
                    "timestamp": bars[-1]["timestamp"],
                    "confidence": 0.8,
                },
            },
            "bars": bars,
        },
        None,
    )

    data = result["data"]
    assert data["action"] == "HOLD"
    assert data["reason"] == "volatility_range_gate blocked entry"
    assert data["preEntryRisk"]["reason"] == "low_volatility_compression"
    assert "range_below_min" in data["preEntryRisk"]["reasons"]


def test_workflow_edge_paths_preserve_compatible_node_contract_paths() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-contract-canonicalization",
            "name": "Contract Canonicalization",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
                {"nodeId": "plan", "type": "signal.trade_plan", "title": "Plan", "config": {}},
                {"nodeId": "quote", "type": "source.market_quote", "title": "Quote", "config": {"symbol": "MNQ"}},
                {"nodeId": "guardrails", "type": "risk.signal_guardrails", "title": "Guardrails", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$.data"},
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$.data"},
                {"fromNodeId": "signals", "toNodeId": "plan", "toInputKey": "strategy", "fromPath": "$.data"},
                {"fromNodeId": "quote", "toNodeId": "guardrails", "toInputKey": "market", "fromPath": "$"},
            ],
            "outputNodeId": "plan",
        }
    )

    edges = {(edge.from_node_id, edge.to_node_id, edge.to_input_key): edge.from_path for edge in workflow.edges}
    assert edges[("bars", "features", "bars")] == "$.data.bars"
    assert edges[("features", "decision", "features")] == "$.data"
    assert edges[("decision", "signals", "decision")] == "$.data"
    assert edges[("signals", "plan", "strategy")] == "$.data"
    assert edges[("quote", "guardrails", "market")] == "$"


@pytest.mark.asyncio
async def test_preset_store_uses_json_catalog_as_single_default_source(tmp_path) -> None:
    preset_store = StrategyStudioPresetStore(tmp_path / "presets-runtime.json")
    await preset_store.initialize()

    preset = preset_store.get_preset("trend_coded")

    assert preset.version == "1.1.0"
    node_ids = {node.node_id for node in preset.workflow.nodes}
    assert "bars-source-execution" in node_ids
    assert "bars-source-trend" in node_ids


@pytest.mark.asyncio
async def test_spec_deployments_are_versioned_per_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace().model_copy(deep=True)
    primary_workflow = workspace.workflow_definitions[0].model_copy(deep=True)
    secondary_workflow = primary_workflow.model_copy(deep=True)
    secondary_workflow.workflow_id = "wf-secondary"
    secondary_workflow.name = "Secondary Workflow"
    workspace.workflow_definitions = [primary_workflow, secondary_workflow]
    workspace.selected_workflow_id = primary_workflow.workflow_id
    await store.save_workspace(workspace)

    first_primary = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workflowId=primary_workflow.workflow_id)
    )
    first_secondary = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workflowId=secondary_workflow.workflow_id)
    )
    second_primary = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workflowId=primary_workflow.workflow_id)
    )

    assert first_primary.deployment.deploy_version == 1
    assert first_secondary.deployment.deploy_version == 1
    assert second_primary.deployment.deploy_version == 2

    primary_deployments = service.list_spec_deployments(
        workflow_id=primary_workflow.workflow_id
    ).items
    secondary_deployments = service.list_spec_deployments(
        workflow_id=secondary_workflow.workflow_id
    ).items

    assert [item.deploy_version for item in primary_deployments] == [2, 1]
    assert all(item.workflow_id == primary_workflow.workflow_id for item in primary_deployments)
    assert [item.deploy_version for item in secondary_deployments] == [1]
    assert all(item.workflow_id == secondary_workflow.workflow_id for item in secondary_deployments)

    runtime_primary = service.get_runtime_summary(workflow_id=primary_workflow.workflow_id)
    runtime_secondary = service.get_runtime_summary(workflow_id=secondary_workflow.workflow_id)

    assert runtime_primary.latest_deployment is not None
    assert runtime_primary.latest_deployment.workflow_id == primary_workflow.workflow_id
    assert runtime_primary.latest_deployment.deploy_version == 2
    assert runtime_secondary.latest_deployment is not None
    assert runtime_secondary.latest_deployment.workflow_id == secondary_workflow.workflow_id
    assert runtime_secondary.latest_deployment.deploy_version == 1


def test_list_spec_deployments_filters_by_workspace_and_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace().model_copy(deep=True)
    workspace.spec_deployments = [
        StrategyStudioSpecDeploymentRecord(
            deploymentId="dep-old",
            deployVersion=12,
            packageKey="guest-default-workspace__wf-trend-v12",
            versionLabel="v12",
            workspaceId=workspace.workspace_id,
            workflowId="wf-trend",
            workflowName="TrendTracker 2.1 Pro",
            schemaVersion="strategy-spec/v1",
            specHash="hash-v12",
            deployedAt="2026-06-10T01:00:00+00:00",
            specDeployTopic="strategy.spec.deploy",
        ),
        StrategyStudioSpecDeploymentRecord(
            deploymentId="dep-new",
            deployVersion=13,
            packageKey="guest-default-workspace__wf-trend-v13",
            versionLabel="v13",
            workspaceId=workspace.workspace_id,
            workflowId="wf-trend",
            workflowName="TrendTracker 2.1 Pro",
            schemaVersion="strategy-spec/v1",
            specHash="hash-v13",
            deployedAt="2026-06-10T02:00:00+00:00",
            specDeployTopic="strategy.spec.deploy",
        ),
        StrategyStudioSpecDeploymentRecord(
            deploymentId="dep-other",
            deployVersion=1,
            packageKey="guest-default-workspace__wf-other",
            versionLabel="v1",
            workspaceId=workspace.workspace_id,
            workflowId="wf-other",
            workflowName="Other Workflow",
            schemaVersion="strategy-spec/v1",
            specHash="hash-other",
            deployedAt="2026-06-10T03:00:00+00:00",
            specDeployTopic="strategy.spec.deploy",
        ),
    ]
    store._workspaces[workspace.workspace_id] = workspace

    response = service.list_spec_deployments(
        workspace_id=workspace.workspace_id,
        workflow_id="wf-trend",
    )

    assert [item.deployment_id for item in response.items] == ["dep-new", "dep-old"]
    assert {item.workflow_id for item in response.items} == {"wf-trend"}


@pytest.mark.asyncio
async def test_spec_deploy_keeps_only_explicit_workflow_bar_subscriptions(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace().model_copy(deep=True)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-explicit-5m-only",
            "name": "Explicit 5m Only",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": "5m",
                "duration": "30d",
            },
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
        }
    )
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id

    response = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workspace=workspace, workflowId=workflow.workflow_id)
    )

    subscriptions = response.normalized_spec.data_subscription_spec.subscriptions
    timeframes = sorted(
        {
            str(item.timeframe)
            for item in subscriptions
            if str(item.stream).strip().lower() == "bars"
        }
    )

    assert timeframes == ["5m"]


@pytest.mark.asyncio
async def test_spec_deploy_ignores_legacy_subscription_targets_when_explicit_nodes_exist(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace().model_copy(deep=True)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-explicit-nodes-only",
            "name": "Explicit Nodes Only",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": "1h",
                "duration": "30d",
                "subscriptionTargets": [
                    {
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                        "historyLookback": "30d",
                        "realtimeRequired": True,
                        "metadata": {"source": "execution_profile"},
                    },
                    {
                        "symbol": "MNQ",
                        "stream": "ticker",
                        "realtimeRequired": True,
                        "metadata": {"source": "execution_profile"},
                    },
                ],
            },
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
        }
    )
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id

    response = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workspace=workspace, workflowId=workflow.workflow_id)
    )

    subscriptions = response.normalized_spec.data_subscription_spec.subscriptions
    assert len(subscriptions) == 1
    assert subscriptions[0].stream == "bars"
    assert subscriptions[0].timeframe == "5m"


@pytest.mark.asyncio
async def test_prepare_workspace_refreshes_stale_subscription_spec_from_explicit_nodes(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace().model_copy(deep=True)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-refresh-subscriptions",
            "name": "Refresh Subscriptions",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": "1h",
                "duration": "30d",
                "subscriptionTargets": [
                    {
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                        "historyLookback": "30d",
                        "realtimeRequired": True,
                        "metadata": {"source": "execution_profile"},
                    }
                ],
            },
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "historyLookback": "10d"},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
        }
    )
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    workspace.strategy_spec = StrategySpecDocument.model_validate(
        {
            "metadata": {
                "workflowId": workflow.workflow_id,
                "name": workflow.name,
                "sourceWorkspaceId": workspace.workspace_id,
            },
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {
                        "subscriptionId": "bars:MNQ:1h",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                        "historyLookback": "30d",
                        "realtimeRequired": True,
                    }
                ]
            },
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "bars-source",
                        "type": "source.market_bars",
                        "title": "Market Bars",
                        "enabled": True,
                        "config": {"symbol": "MNQ", "timeframe": "5m", "historyLookback": "10d"},
                    }
                ],
                "edges": [],
                "outputNodeId": "bars-source",
            },
        }
    )

    prepared = service._prepare_workspace_for_strategy_spec(workspace=workspace, workflow_id=workflow.workflow_id)

    subscriptions = prepared.strategy_spec.data_subscription_spec.subscriptions
    assert len(subscriptions) == 1
    assert subscriptions[0].stream == "bars"
    assert subscriptions[0].timeframe == "5m"
    assert subscriptions[0].history_lookback == "10d"


@pytest.mark.asyncio
async def test_default_runtime_profile_accepts_legacy_trend_tracker_node(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    response = service.check_runtime_compatibility(
        StrategyStudioCompatibilityCheckRequest(
            workspace=store.get_workspace(),
            workflowId="trend-tracker-v1",
        )
    )

    assert response.compatible is True
    assert "strategy.trend_tracker" in response.runtime_profile.supported_node_types
    assert not any("Unsupported node types" in issue for issue in response.issues)


@pytest.mark.asyncio
async def test_default_runtime_profile_accepts_trend_guardrails_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    response = service.check_runtime_compatibility(
        StrategyStudioCompatibilityCheckRequest(
            workspace=store.get_workspace(),
            workflowId="wf-bdfcce0fb3",
        )
    )

    assert response.compatible is True
    assert "decision.signal_rule_engine" in response.runtime_profile.supported_node_types
    assert "risk.trend_guardrails" in response.runtime_profile.supported_node_types
    assert not any("Unsupported node types" in issue for issue in response.issues)


@pytest.mark.asyncio
async def test_delete_last_workflow_removes_it_from_workspace(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace()
    workflow_id = workspace.workflow_definitions[0].workflow_id

    deleted = await service.delete_workflow(workflow_id)

    assert deleted is True
    refreshed = store.get_workspace()
    assert refreshed.workflow_definitions == []
    assert refreshed.selected_workflow_id is None


@pytest.mark.asyncio
async def test_workflow_store_avoids_duplicate_workflows_file_when_workspace_store_exists(tmp_path) -> None:
    workspace_store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
        workspace_store=workspace_store,
    )

    await workflow_store.initialize()

    assert not (tmp_path / "workflows.json").exists()


@pytest.mark.asyncio
async def test_run_trend_tracker_workflow_with_inline_bars(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace()
    workflow = workspace.workflow_definitions[0].model_copy(deep=True)
    for node in workflow.nodes:
        if node.node_id == "trend-tracker":
            node.config.update(
                {
                    "useAdxFilter": False,
                    "autoSlopeThresh": False,
                    "capFloor": 1.0,
                }
            )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workspace=workspace,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert len(response.run.node_runs) == 3
    bars_output = next(node.output for node in response.run.node_runs if node.node_id == "bars-source")
    assert bars_output["type"] == "market_bars"
    assert isinstance(bars_output["data"]["bars"], list)
    assert response.run.output is not None
    assert response.run.output["status"] == "ready"
    assert response.run.output["latestSignal"]["action"] == "BUY"
    trend_output = next(node.output for node in response.run.node_runs if node.node_id == "trend-tracker")
    assert trend_output["summary"]["trades"] == 0
    assert trend_output["summary"]["position"] == "flat"
    assert trend_output["summary"]["entryPrice"] is None

    persisted = service.get_workflow_run(response.run.run_id)
    assert persisted.run_id == response.run.run_id
    node_runs = service.list_workflow_run_nodes(response.run.run_id)
    assert len(node_runs.items) == 3
    trend_tracker_node = service.get_workflow_run_node(response.run.run_id, "trend-tracker")
    assert trend_tracker_node.node_id == "trend-tracker"
    bars_preview = service.get_artifact_preview(f"{response.run.run_id}:bars-source:output")
    assert bars_preview.type == "bars"
    assert bars_preview.preview["type"] == "bars_preview"
    bars_page = service.get_artifact_page(f"{response.run.run_id}:bars-source:output", page=1, page_size=25)
    assert bars_page.total >= 25
    assert len(bars_page.rows) == 25
    signals_chart = service.get_artifact_chart(f"{response.run.run_id}:trade-plan:output")
    assert signals_chart.chart["chartType"] == "candles_with_markers"
    events = service.list_workflow_run_events(response.run.run_id)
    assert events["items"]

    second_response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workspace=workspace,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )
    second_node = service.get_workflow_run_node(second_response.run.run_id, "trend-tracker")
    assert second_node.metrics["cacheEnabled"] is True
    assert second_node.metrics["cacheHit"] is True

    debug_run = await service.debug_run_node(
        "signal.trade_plan",
        StrategyStudioNodeDebugRunRequest(
            config={},
            resolvedInputs={
                "strategy": {
                    "latestSignal": {"symbol": "MNQ", "action": "BUY", "price": 123.0, "timestamp": "2026-01-01T00:00:00Z"},
                    "summary": {"signals": 1},
                    "signals": [],
                }
            },
        ),
    )
    assert debug_run.status == "completed"
    assert debug_run.output["status"] == "ready"

    async_response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workspace=workspace,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
            asyncMode=True,
        )
    )
    assert async_response.run.status == "queued"
    for _ in range(40):
        refreshed_async_run = service.get_workflow_run(async_response.run.run_id)
        if refreshed_async_run.status in {"completed", "failed"}:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("async workflow run did not finish in time")
    assert refreshed_async_run.status == "completed"


@pytest.mark.asyncio
async def test_debug_run_trend_guardrails_returns_degraded_decision(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "risk.trend_guardrails",
        StrategyStudioNodeDebugRunRequest(
            config={
                "allowThreshold": 0.8,
                "degradeThreshold": 0.55,
                "maxDistanceToVwapAtr": 1.2,
                "degradePositionMultiplier": 0.5,
            },
            resolvedInputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "symbol": "MNQ",
                        "action": "BUY",
                        "quantity": 2.0,
                        "timestamp": "2026-03-11T14:42:00+00:00",
                    },
                },
                "features": {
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
                "trendFeatures": {
                    "data": {
                        "latest": {
                            "close": 204.0,
                            "hma": 200.0,
                        }
                    }
                },
                "execution": {
                    "data": {
                        "spreadTicks": 1.0,
                        "estimatedSlippageTicks": 1.2,
                        "liquidityScore": 0.7,
                    }
                },
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["data"]["preEntryRisk"]["decision"] == "degrade"
    assert debug_run.output["data"]["executionTarget"] == "limit"
    assert debug_run.output["data"]["effectiveQuantity"] == 1.0


@pytest.mark.asyncio
async def test_trend_guardrails_block_preserves_original_entry_action() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="trend_guardrails",
        type="risk.trend_guardrails",
        title="Trend Guardrails",
        config={"requireMtfAlignment": True},
    )

    output = await engine._execute_trend_guardrails(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {
                    "symbol": "MNQ",
                    "action": "SELL",
                    "side": "SELL",
                    "quantity": 1.0,
                    "timestamp": "2026-06-15T10:00:00+00:00",
                },
            },
            "features": {"data": {"latest": {"close": 30547.0, "hma": 30647.0, "adx": 28.94}}},
            "trendFeatures": {"data": {"latest": {"close": 30680.0, "hma": 30600.0}}},
        },
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-test", name="Guardrail Test"),
            inputs={},
            variables={},
        ),
    )

    data = output["data"]
    assert data["action"] == "HOLD"
    assert data["blockedAction"] == "SELL"
    assert data["blockedSide"] == "SELL"
    assert data["preEntryRisk"]["decision"] == "block"
    assert data["preEntryRisk"]["direction"] == "short"


@pytest.mark.asyncio
async def test_trend_guardrails_evaluates_all_duplicate_trend_feature_edges(tmp_path) -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-mtf-guardrail",
        name="MTF Guardrail",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="primary_bars",
                type="source.market_bars",
                title="Primary Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 100, "bars": _build_bars(120)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="primary_features",
                type="feature.indicator_pack",
                title="Primary Features",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={"strategyType": "stock_swing_trend_breakout_research"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_1h",
                type="source.market_bars",
                title="1h Bars",
                config={"symbol": "MNQ", "timeframe": "1h", "lookbackBars": 100, "bars": _build_bars(120)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend_1h",
                type="feature.indicator_pack",
                title="1h Trend",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d", "lookbackBars": 100, "bars": _build_downtrend_bars(120)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend_1d",
                type="feature.indicator_pack",
                title="1d Trend",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.trend_guardrails",
                title="Trend Guardrails",
                config={"requireMtfAlignment": True, "blockOnMtfMisalignment": True, "minAdx": 20},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="primary_bars", toNodeId="primary_features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="primary_features", toNodeId="decision", toInputKey="features"),
            StrategyStudioWorkflowEdge(fromNodeId="decision", toNodeId="guardrails", toInputKey="decision"),
            StrategyStudioWorkflowEdge(fromNodeId="primary_features", toNodeId="guardrails", toInputKey="features"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_1h", toNodeId="trend_1h", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="trend_1h", toNodeId="guardrails", toInputKey="trendFeatures"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="trend_1d", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="trend_1d", toNodeId="guardrails", toInputKey="trendFeatures"),
        ],
        outputNodeId="guardrails",
    )

    service = StrategyStudioService(
        workspace_store=StrategyStudioWorkspaceStore(tmp_path / "workspace.json"),
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    bindings = service.resolve_workflow_bindings("wf-mtf-guardrail", inline_workflow=workflow)
    guardrail_bindings = next(item for item in bindings.items if item["nodeId"] == "guardrails")
    trend_features_binding = next(item for item in guardrail_bindings["inputs"] if item["inputKey"] == "trendFeatures")
    assert trend_features_binding["sourceType"] == "edges"
    assert trend_features_binding["sourceValue"] == ["trend_1h.$", "trend_1d.$"]
    assert trend_features_binding["edgeCount"] == 2

    response = await engine.run(workflow)
    guardrail_run = next(item for item in response.node_runs if item.node_id == "guardrails")

    assert response.output["data"]["action"] == "HOLD"
    assert response.output["data"]["blockedAction"] == "BUY"
    assert response.output["data"]["preEntryRisk"]["decision"] == "block"
    assert response.output["data"]["preEntryRisk"]["diagnostics"]["higherTimeframeBiases"] == ["long", "short"]


@pytest.mark.asyncio
async def test_mnq_trend_tracker_uses_trendtracker_state_machine_not_generic_rule() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={"strategyType": "mnq_trend_tracker_pro", "minStarRating": 4},
    )

    output = await engine._execute_signal_rule_engine(  # noqa: SLF001
        node,
        {
            "features": {
                "data": {
                    "latest": {
                        "symbol": "MNQ",
                        "close": 105.0,
                        "hma": 100.0,
                        "rsi": 60.0,
                        "adx": 30.0,
                    },
                    "bars": _build_bars(20),
                }
            }
        },
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-test", name="MNQ TrendTracker"),
            inputs={},
            variables={},
        ),
    )

    assert output["data"]["action"] == "HOLD"
    assert output["data"]["reason"] == "trendtracker_insufficient_bars"
    assert output["trace"]["rule"] == "trendtracker_2_pro"


@pytest.mark.asyncio
async def test_signal_rule_engine_uses_bar_timestamp_in_decision_output(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "decision.signal_rule_engine",
        StrategyStudioNodeDebugRunRequest(
            config={"strategyType": "stock_swing_trend_breakout_research", "direction": "long_only"},
            resolvedInputs={
                "features": {
                    "data": {
                        "latest": {
                            "symbol": "SPY",
                            "close": 105.0,
                            "hma": 100.0,
                            "rsi": 60.0,
                            "adx": 20.0,
                            "timestamp": "2026-03-11T14:40:00+00:00",
                        }
                    }
                }
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["data"]["timestamp"] == "2026-03-11T14:40:00+00:00"


@pytest.mark.asyncio
async def test_signal_rule_engine_hold_exposes_rule_trace(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "decision.signal_rule_engine",
        StrategyStudioNodeDebugRunRequest(
            config={"strategyType": "stock_swing_trend_breakout_research", "direction": "long_only"},
            resolvedInputs={
                "features": {
                    "data": {
                        "latest": {
                            "symbol": "SPY",
                            "close": 99.0,
                            "hma": 100.0,
                            "rsi": 49.0,
                            "adx": 12.0,
                            "timestamp": "2026-03-11T14:40:00+00:00",
                        }
                    }
                }
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["data"]["action"] == "HOLD"
    assert debug_run.output["data"]["reason"] == "signal_rule_engine"
    assert debug_run.output["trace"]["rule"] == "stock_swing_trend_breakout_research"
    assert "close_above_hma" in debug_run.output["trace"]["reasons"]
    assert "rsi_breakout" in debug_run.output["trace"]["reasons"]
    assert "adx_strength" in debug_run.output["trace"]["reasons"]


@pytest.mark.asyncio
async def test_trade_signal_batch_carries_hold_rule_trace_in_summary(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    rule_trace = {
        "rule": "trendtracker_2_pro",
        "reasons": ["stars_below_minimum"],
        "latest": {"longStars": 2, "shortStars": 1, "minStars": 4},
    }

    debug_run = await service.debug_run_node(
        "execution.trade_signal_batch",
        StrategyStudioNodeDebugRunRequest(
            config={},
            resolvedInputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "symbol": "MNQ",
                        "action": "HOLD",
                        "confidence": 0.32,
                        "price": 19000.0,
                        "entryPrice": 19000.0,
                        "timestamp": "2026-03-11T14:40:00+00:00",
                        "reason": "trendtracker_spacing_or_threshold_blocked",
                    },
                    "trace": rule_trace,
                    "meta": {"engine": "rules"},
                }
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["summary"]["signals"] == 0
    assert debug_run.output["summary"]["reason"] == "trendtracker_spacing_or_threshold_blocked"
    assert debug_run.output["summary"]["ruleTrace"] == rule_trace
    assert debug_run.output["trace"] == rule_trace


@pytest.mark.asyncio
async def test_trade_signal_batch_preserves_decision_signal_rows(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "execution.trade_signal_batch",
        StrategyStudioNodeDebugRunRequest(
            config={},
            resolvedInputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "action": "BUY",
                        "signals": [
                            {
                                "timestamp": "2026-03-11T14:40:00+00:00",
                                "symbol": "MNQ",
                                "side": "BUY",
                                "price": 19000.0,
                                "reason": "coded_signal_long",
                            },
                            {
                                "timestamp": "2026-03-11T15:10:00+00:00",
                                "symbol": "MNQ",
                                "side": "SELL",
                                "price": 19025.0,
                                "reason": "coded_signal_short",
                            },
                        ],
                    },
                }
            },
        ),
    )

    signals = debug_run.output["data"]["signals"]
    assert debug_run.status == "completed"
    assert len(signals) == 2
    assert signals[0]["action"] == "BUY"
    assert signals[0]["entryPrice"] == 19000.0
    assert signals[1]["action"] == "SELL"
    assert debug_run.output["data"]["latestSignal"]["reason"] == "coded_signal_short"


@pytest.mark.asyncio
async def test_workflow_first_crud_uses_workflow_endpoints(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
        workspace_store=store,
    )
    preset_store = StrategyStudioPresetStore(
        tmp_path / "presets.json",
    )
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
        workspace_store=store,
    )
    run_store = StrategyStudioWorkflowRunStore(
        tmp_path / "runs.json",
        workspace_store=store,
    )
    await workflow_store.initialize()
    await preset_store.initialize()
    await preset_store.save_preset(
        StrategyStudioPreset(
            presetId="trend_coded",
            version="1.1.0",
            name="Installed Trend Tracker",
            baseName="Installed Trend Tracker",
            workflow=StrategyStudioWorkflowDefinition(
                workflowId="trend-coded-template",
                name="Installed Trend Tracker",
                category="signal",
                nodes=[
                    StrategyStudioWorkflowNode(
                        nodeId="bars-source-execution",
                        type="input.market_bars",
                        title="Execution Bars",
                        config={"symbol": "{{symbol}}", "timeframe": "{{timeframe}}", "lookbackBars": 720},
                    ),
                    StrategyStudioWorkflowNode(
                        nodeId="bars-source-trend",
                        type="input.market_bars",
                        title="Trend Bars",
                        config={"symbol": "{{symbol}}", "timeframe": "{{timeframe}}", "lookbackBars": 720},
                    ),
                    StrategyStudioWorkflowNode(
                        nodeId="coded-signal",
                        type="decision.coded_signal",
                        title="Coded Signal",
                        config={
                            "sourceCode": (
                                "def generate_signals(context):\n"
                                "    executionFeatures = context.get('executionFeatures')\n"
                                "    trendFeatures = context.get('trendFeatures')\n"
                                "    return []\n"
                            )
                        },
                    ),
                    StrategyStudioWorkflowNode(
                        nodeId="trade-signal-batch",
                        type="execution.trade_signal_batch",
                        title="Trade Signal Batch",
                        config={},
                    ),
                ],
                edges=[
                    StrategyStudioWorkflowEdge(
                        fromNodeId="bars-source-execution",
                        toNodeId="coded-signal",
                        toInputKey="bars",
                        fromPath="$.data.bars",
                    ),
                    StrategyStudioWorkflowEdge(
                        fromNodeId="coded-signal",
                        toNodeId="trade-signal-batch",
                        toInputKey="decision",
                        fromPath="$",
                    ),
                ],
                outputNodeId="trade-signal-batch",
            ),
            parameters={
                "fields": [
                    {"name": "symbol", "default": "MNQ"},
                    {"name": "timeframe", "default": "5m"},
                    {"name": "duration", "default": "10d"},
                ]
            },
        )
    )
    await binding_store.initialize(workflow_store)
    await run_store.initialize()
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=workflow_store,
        binding_store=binding_store,
        run_store=run_store,
        preset_store=preset_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    catalog = service.list_workflows()
    assert catalog.items

    created = await service.create_workflow(name="Momentum Flow")
    assert created.workflow.name == "Momentum Flow"
    assert created.workflow.workflow_id.startswith("wf-")
    catalog_after_create = service.list_workflows()
    catalog_ids_after_create = {item.workflow_id for item in catalog_after_create.items}
    assert "trend-tracker-v1" in catalog_ids_after_create
    assert created.workflow.workflow_id in catalog_ids_after_create

    loaded = service.get_workflow(created.workflow.workflow_id)
    assert loaded.workflow.workflow_id == created.workflow.workflow_id
    assert loaded.binding.strategy_id is None

    updated_workflow = loaded.workflow.model_copy(deep=True)
    updated_workflow.description = "Workflow-first phase 1"
    updated = await service.save_workflow(
        updated_workflow,
        source_workspace_id=loaded.source_workspace_id,
    )
    assert updated.workflow.description == "Workflow-first phase 1"

    cloned = await service.create_workflow(
        name="Momentum Flow Copy",
        clone_from_workflow_id=updated.workflow.workflow_id,
    )
    assert cloned.workflow.name == "Momentum Flow Copy"
    assert cloned.workflow.workflow_id != updated.workflow.workflow_id
    assert cloned.workflow.nodes == updated.workflow.nodes

    deleted = await service.delete_workflow(created.workflow.workflow_id)
    assert deleted is True
    with pytest.raises(KeyError):
        service.get_workflow(created.workflow.workflow_id)

    preset_list = service.list_presets()
    assert preset_list.items
    installed = await service.create_workflow_from_preset(
        StrategyStudioWorkflowFromPresetRequest(
            presetId="trend_coded",
            name="Installed Trend Tracker v1",
            parameters={"symbol": "ES", "timeframe": "15m", "duration": "20d"},
        )
    )
    assert installed.workflow.name == "Installed Trend Tracker"
    assert installed.workflow.execution_profile.symbol == "ES"
    installed_node_ids = {node.node_id for node in installed.workflow.nodes}
    assert "bars-source-execution" in installed_node_ids
    assert "bars-source-trend" in installed_node_ids
    coded_signal = next(node for node in installed.workflow.nodes if node.node_id == "coded-signal")
    assert "executionFeatures" in str(coded_signal.config.get("sourceCode") or "")
    assert "trendFeatures" in str(coded_signal.config.get("sourceCode") or "")
    workflow_summaries = service.list_workflows().items
    installed_summary = next(item for item in workflow_summaries if item.workflow_id == installed.workflow.workflow_id)
    assert installed_summary.origin.preset_id == "trend_coded"
    assert installed_summary.metadata["presetId"] == "trend_coded"

    installed_with_defaults = await service.create_workflow_from_preset(
        StrategyStudioWorkflowFromPresetRequest(
            presetId="trend_coded",
            name="Installed Trend Tracker v2",
        )
    )
    assert installed_with_defaults.workflow.workflow_id == installed.workflow.workflow_id
    assert installed_with_defaults.workflow.name == "Installed Trend Tracker"
    assert installed_with_defaults.workflow.execution_profile.symbol == "MNQ"
    assert installed_with_defaults.workflow.execution_profile.timeframe == "5m"
    assert "{{symbol}}" not in json.dumps(
        installed_with_defaults.workflow.model_dump(by_alias=True),
        ensure_ascii=False,
    )
    installed_matches = [
        item.workflow_id
        for item in service.list_workflows().items
        if item.origin.preset_id == "trend_coded"
    ]
    assert installed_matches == [installed.workflow.workflow_id]


@pytest.mark.asyncio
async def test_build_strategy_draft_prefers_selected_workflow_symbol(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    workspace = store.get_workspace()
    workspace.watchlist_symbols = ["NQ", "ES"]
    workflow = workspace.workflow_definitions[0].model_copy(deep=True)
    workflow.execution_profile.symbol = "MES"
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    await store.save_workspace(workspace)

    draft = service.build_strategy_draft()

    assert draft.strategy_payload["symbol"] == "MES"
    assert draft.strategy_payload["templateId"] == "stage_graph_spec"
    assert draft.strategy_payload["strategyType"] == "stage_graph_spec"
    assert draft.strategy_payload["strategy_type"] == "stage_graph_spec"
    params = {
        item["name"]: item["value"]
        for item in draft.strategy_payload["parameters"]
    }
    assert params["workflow_id"] == workflow.workflow_id
    assert params["strategy_spec"]["stageGraphSpec"]["nodes"]


@pytest.mark.asyncio
async def test_preset_validate_and_import_round_trip(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    preset_store = StrategyStudioPresetStore(tmp_path / "presets.json")
    await preset_store.initialize()
    service = StrategyStudioService(
        workspace_store=store,
        preset_store=preset_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    yaml_payload = """
preset:
  id: test_preset_import
  version: 1.0.0
  name: Test Preset Import
  category: signal
  lifecycle:
    status: draft
    requires_review: true
  workflow:
    name: Test Preset Import
    category: signal
    executionProfile:
      mode: research
      symbol: MNQ
      timeframe: 5m
      duration: 10d
    outputContract:
      type: trade_signal_batch
      publishable: true
    nodes:
      - nodeId: bars-source
        type: source.market_bars
        title: Market Bars
        config:
          symbol: MNQ
          timeframe: 5m
          lookbackBars: 200
      - nodeId: coded-signal
        type: decision.coded_signal
        title: Coded Signal
        config:
          entryFunction: generate_signal
          sourceCode: |
            def generate_signal(inputs, config, helpers):
                return {"action": "BUY", "symbol": "MNQ", "confidence": 0.5, "reason": "test"}
      - nodeId: trade-signal-batch
        type: execution.trade_signal_batch
        title: Trade Signal Batch
        config: {}
    edges:
      - fromNodeId: bars-source
        toNodeId: coded-signal
        toInputKey: bars
        fromPath: $.data.bars
      - fromNodeId: coded-signal
        toNodeId: trade-signal-batch
        toInputKey: decision
        fromPath: $
    outputNodeId: trade-signal-batch
"""
    validation = service.validate_preset(
        StrategyStudioPresetValidateRequest(contentType="yaml", content=yaml_payload)
    )
    assert validation.ok is True
    assert validation.normalized_preset is not None

    imported = await service.import_preset(
        StrategyStudioPresetImportRequest(
            contentType="yaml",
            content=yaml_payload,
            conflictPolicy="overwrite",
        )
    )
    assert imported.preset.preset_id == "test_preset_import"
    assert service.get_preset("test_preset_import").preset.name == "Test Preset Import"


@pytest.mark.asyncio
async def test_update_workflow_binding_requires_workflow_symbol(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    workspace = store.get_workspace()
    workflow = workspace.workflow_definitions[0].model_copy(deep=True)
    workflow.execution_profile.symbol = None
    workflow.execution_profile.subscription_targets = []
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    await store.save_workspace(workspace)

    with pytest.raises(ValueError, match="workflow symbol is not configured"):
        await service.update_workflow_binding(
            workflow.workflow_id,
            StrategyStudioBinding(strategyId="strategy-1", strategyName="Strategy 1", online=False),
        )


@pytest.mark.asyncio
async def test_update_workflow_binding_migrates_legacy_strategy_template(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
        workspace_store=store,
    )
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
        workspace_store=store,
    )
    await workflow_store.initialize()
    await binding_store.initialize(workflow_store)
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=workflow_store,
        binding_store=binding_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    workflow = store.get_workspace().workflow_definitions[0]

    response = await service.update_workflow_binding(
        workflow.workflow_id,
        StrategyStudioBinding(
            strategyId="strategy-1",
            strategyName="Strategy 1",
            templateId="strategy_studio_signal",
            online=False,
        ),
    )

    assert response.binding.template_id == "stage_graph_spec"
    assert binding_store.get_binding(workflow.workflow_id).template_id == "stage_graph_spec"


@pytest.mark.asyncio
async def test_subflow_node_executes_child_workflow_and_persists_child_run(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
        workspace_store=store,
    )
    preset_store = StrategyStudioPresetStore(
        tmp_path / "presets.json",
    )
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
        workspace_store=store,
    )
    run_store = StrategyStudioWorkflowRunStore(
        tmp_path / "runs.json",
        workspace_store=store,
    )
    await workflow_store.initialize()
    await preset_store.initialize()
    await binding_store.initialize(workflow_store)
    await run_store.initialize()
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=workflow_store,
        binding_store=binding_store,
        run_store=run_store,
        preset_store=preset_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    child = service.get_workflow("trend-tracker-v1").workflow.model_copy(deep=True)
    for node in child.nodes:
        if node.node_id == "trend-tracker":
            node.config.update(
                {
                    "useAdxFilter": False,
                    "autoSlopeThresh": False,
                    "capFloor": 1.0,
                }
            )
    await service.save_workflow(child, source_workspace_id=service.get_workflow("trend-tracker-v1").source_workspace_id)

    created = await service.create_workflow(name="Parent Subflow Flow")
    parent = StrategyStudioWorkflowDefinition(
        workflowId=created.workflow.workflow_id,
        name="Parent Subflow Flow",
        category="signal",
        description="Parent workflow that delegates to Trend Tracker.",
        executionProfile=StrategyStudioWorkflowExecutionProfile(
            mode="research",
            symbol="MNQ",
            timeframe="5m",
            duration="10d",
            timezone="America/New_York",
        ),
        outputContract=StrategyStudioWorkflowOutputContract(type="trade_signal_batch", publishable=True),
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars-source",
                type="input.market_bars",
                title="Market Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend-subflow",
                type="workflow.subflow",
                title="TrendTracker Subflow",
                config={
                    "workflowId": "trend-tracker-v1",
                    "inputMapping": {"bars": "$.bars"},
                    "outputPath": "$",
                },
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars-source",
                toNodeId="trend-subflow",
                toInputKey="bars",
                fromPath="$.bars",
            )
        ],
        outputNodeId="trend-subflow",
    )
    await service.save_workflow(parent, source_workspace_id=created.source_workspace_id)

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflowId=parent.workflow_id,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert response.run.output is not None
    assert response.run.output["subflowWorkflowId"] == "trend-tracker-v1"
    assert response.run.output["result"]["status"] == "ready"
    child_run_id = response.run.output["subflowRunId"]
    child_run = service.get_workflow_run(child_run_id)
    assert child_run.workflow_id == "trend-tracker-v1"
    assert child_run.status == "completed"


@pytest.mark.asyncio
async def test_second_phase_nodes_can_run_signal_pipeline(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
        workspace_store=store,
    )
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
        workspace_store=store,
    )
    run_store = StrategyStudioWorkflowRunStore(
        tmp_path / "runs.json",
        workspace_store=store,
    )
    await workflow_store.initialize()
    await binding_store.initialize(workflow_store)
    await run_store.initialize()
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=workflow_store,
        binding_store=binding_store,
        run_store=run_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    created = await service.create_workflow(name="Phase2 Signal Pipeline")
    workflow = StrategyStudioWorkflowDefinition(
        workflowId=created.workflow.workflow_id,
        name="Phase2 Signal Pipeline",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="decision", toNodeId="signals", toInputKey="decision", fromPath="$"),
        ],
        outputNodeId="signals",
    )
    await service.save_workflow(workflow, source_workspace_id=created.source_workspace_id)

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflowId=workflow.workflow_id,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert response.run.output["type"] == "trade_signal_batch"
    assert len(response.run.node_runs) == 4


@pytest.mark.asyncio
async def test_trade_signal_batch_preserves_option_contract(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-option-contract",
        name="Option Contract Signal",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "SPY",
        "confidence": 0.75,
        "contract": {
            "symbol": "SPY",
            "lastTradeDateOrContractMonth": "20260424",
            "strike": 520,
            "right": "CALL",
            "localSymbol": "SPY   260424C00520000",
        },
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$",
            ),
        ],
        outputNodeId="signals",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(workflow=workflow)
    )

    signals = response.run.output["data"]["signals"]
    assert response.run.status == "completed"
    assert signals[0]["contract"]["lastTradeDateOrContractMonth"] == "20260424"
    assert signals[0]["contract"]["localSymbol"] == "SPY   260424C00520000"
    assert response.run.output["data"]["latestSignal"]["action"] == "BUY"


@pytest.mark.asyncio
async def test_signal_guardrails_accepts_unwrapped_data_inputs(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-unwrapped-guardrails",
        name="Unwrapped Guardrails",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "SPY",
        "confidence": 0.82,
        "price": 505.5,
        "reason": "coded_signal",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="market",
                type="source.market_quote",
                title="Market",
                config={"symbol": "SPY"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="account",
                type="source.account_positions",
                title="Account",
                config={"symbol": "SPY"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.signal_guardrails",
                title="Guardrails",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="guardrails",
                toInputKey="decision",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="market",
                toNodeId="guardrails",
                toInputKey="market",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="account",
                toNodeId="guardrails",
                toInputKey="account",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="guardrails",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$.data",
            ),
        ],
        outputNodeId="signals",
    )

    run = await StrategyStudioWorkflowEngine().run(workflow)

    assert run.status == "completed"
    assert run.output["type"] == "trade_signal_batch"
    signal = run.output["data"]["signals"][0]
    assert signal["symbol"] == "SPY"
    assert signal["action"] == "BUY"
    assert signal["entryPrice"] == 505.5


@pytest.mark.asyncio
async def test_signal_guardrails_counts_only_active_positions(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-active-position-guardrails",
        name="Active Position Guardrails",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "MNQ",
        "confidence": 0.82,
        "price": 30750.0,
        "reason": "coded_signal",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="account",
                type="source.account_positions",
                title="Account",
                config={"symbol": "MNQ"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.signal_guardrails",
                title="Guardrails",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="guardrails",
                toInputKey="decision",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="account",
                toNodeId="guardrails",
                toInputKey="account",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="guardrails",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$.data",
            ),
        ],
        outputNodeId="signals",
    )

    flat_response = await StrategyStudioWorkflowEngine().run(
        workflow,
        inputs={
            "positions": [
                {"symbol": "MES", "position": 0.0},
                {"symbol": "MNQ", "position": 0.0},
            ]
        },
    )

    assert flat_response.output["data"]["latestSignal"]["action"] == "BUY"
    guardrail_run = next(item for item in flat_response.node_runs if item.node_id == "guardrails")
    assert guardrail_run.output["stats"]["rawPositions"] == 2
    assert guardrail_run.output["stats"]["activePositions"] == 0

    active_response = await StrategyStudioWorkflowEngine().run(
        workflow,
        inputs={
            "positions": [
                {"symbol": "SPY", "position": 50.0},
                {"symbol": "MNQ", "position": 0.0},
            ]
        },
    )

    assert active_response.output["data"]["latestSignal"]["action"] == "BUY"
    guardrail_run = next(item for item in active_response.node_runs if item.node_id == "guardrails")
    assert guardrail_run.output["stats"]["activePositions"] == 1


@pytest.mark.asyncio
async def test_trade_plan_accepts_unwrapped_trade_signal_batch_data(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trade-plan-unwrapped-batch",
        name="Trade Plan Unwrapped Batch",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "MNQ",
        "confidence": 0.8,
        "price": 20123.5,
        "reason": "coded_signal",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="batch",
                type="execution.trade_signal_batch",
                title="Batch",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="plan",
                type="signal.trade_plan",
                title="Plan",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="batch",
                toInputKey="decision",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="batch",
                toNodeId="plan",
                toInputKey="strategy",
                fromPath="$.data",
            ),
        ],
        outputNodeId="plan",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(workflow=workflow)
    )

    assert response.run.status == "completed"
    assert response.run.output["status"] == "ready"
    assert response.run.output["latestSignal"]["symbol"] == "MNQ"
    assert response.run.output["latestSignal"]["action"] == "BUY"


@pytest.mark.asyncio
async def test_trade_plan_uses_latest_historical_signal_in_backtest_mode() -> None:
    engine = StrategyStudioWorkflowEngine(market_data_client=None)
    node = StrategyStudioWorkflowNode(
        nodeId="plan",
        type="signal.trade_plan",
        title="Plan",
        config={},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-backtest-trade-plan",
        name="Backtest Trade Plan",
        category="signal",
        nodes=[node],
        edges=[],
        outputNodeId="plan",
    )
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={},
        variables={"runtimeMode": "backtest"},
    )

    output = await engine._execute_trade_plan(
        node,
        {
            "strategy": {
                "signals": [
                    {
                        "symbol": "MNQ",
                        "action": "BUY",
                        "price": 20123.5,
                        "timestamp": "2026-03-11T14:40:00+00:00",
                        "takeProfits": [20140.0, 20160.0],
                        "stopLoss": 20100.0,
                    }
                ],
                "runtimeSignals": [],
                "latestSignal": None,
                "latestHistoricalSignal": {
                    "symbol": "MNQ",
                    "action": "BUY",
                    "price": 20123.5,
                    "timestamp": "2026-03-11T14:40:00+00:00",
                    "takeProfits": [20140.0, 20160.0],
                    "stopLoss": 20100.0,
                },
                "summary": {"signals": 1},
            }
        },
        context,
    )

    assert output["status"] == "ready"
    assert output["latestSignal"]["action"] == "BUY"
    assert output["latestSignal"]["timestamp"] == "2026-03-11T14:40:00+00:00"
    assert output["signals"][0]["action"] == "BUY"


@pytest.mark.asyncio
async def test_trade_signal_batch_keeps_hold_reason_in_summary(tmp_path) -> None:
    engine = StrategyStudioWorkflowEngine(market_data_client=None)
    node = StrategyStudioWorkflowNode(
        nodeId="signals",
        type="execution.trade_signal_batch",
        title="Signals",
        config={},
    )

    output = await engine._execute_trade_signal_batch(
        node,
        {
            "decision": {
                "data": {
                    "action": "HOLD",
                    "symbol": "MES",
                    "confidence": 0.22,
                    "entryPrice": 5310.25,
                    "reason": "direction_filter_blocked_short",
                    "timestamp": "2026-05-25T13:10:00Z",
                }
            }
        },
        None,  # type: ignore[arg-type]
    )

    assert output["data"]["signals"] == []
    assert output["summary"]["action"] == "HOLD"
    assert output["summary"]["reason"] == "direction_filter_blocked_short"
    assert output["summary"]["symbol"] == "MES"


def test_runtime_signal_extraction_does_not_fallback_to_historical_signals() -> None:
    output = {
        "signals": [
            {
                "symbol": "MNQ",
                "action": "BUY",
                "timestamp": "2026-05-25T04:20:00+00:00",
            }
        ],
        "runtimeSignals": [],
        "latestSignal": None,
    }

    assert _extract_runtime_signal_rows(output) == []


def test_trendtracker_realtime_spacing_uses_emitted_signal_state() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker-realtime",
        name="TrendTracker Realtime",
        executionProfile={"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
    )
    context = type(
        "Context",
        (),
        {
            "workflow": workflow,
            "variables": {
                "runtimeMode": "realtime",
                "symbol": "MNQ",
                "__runtimeSignalState__": {"signals": []},
            },
        },
    )()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={
            "strategyType": "trendtracker_2_pro",
            "signalPolicy": {"minStars": 4},
        },
    )
    bars = _bars_through_latest_trendtracker_signal(_build_bars(300), dict(node.config))

    decision = engine._evaluate_trendtracker_rule(
        node=node,
        bars=bars,
        latest={},
        context=context,  # type: ignore[arg-type]
    )

    assert decision["action"] == "BUY"
    assert decision["reason"] == "trendtracker_buy_qualified"
    assert decision["trace"]["runtimeSignalState"]["signalsToday"] == 0


def test_trendtracker_realtime_ignores_reentry_flag_in_signal_layer() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker-reentry-policy",
        name="TrendTracker Reentry Policy",
        executionProfile={"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
    )
    context = type(
        "Context",
        (),
        {
            "workflow": workflow,
            "variables": {
                "runtimeMode": "realtime",
                "symbol": "MNQ",
                "__runtimeSignalState__": {
                    "signals": [
                        {
                            "symbol": "MNQ",
                            "side": "SELL",
                            "timestamp": "2026-01-01T01:00:00+00:00",
                        }
                    ],
                },
            },
        },
    )()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={
            "strategyType": "trendtracker_2_pro",
            "signalPolicy": {"minStars": 4},
        },
    )
    bars = _bars_through_latest_trendtracker_signal(_build_downtrend_bars(300), dict(node.config))

    decision = engine._evaluate_trendtracker_rule(
        node=node,
        bars=bars,
        latest={},
        context=context,  # type: ignore[arg-type]
    )

    assert decision["action"] == "SELL"
    assert decision["reason"] == "trendtracker_sell_qualified"
    assert decision["trace"]["runtimeSignalState"]["lastSignalSide"] == "SELL"


def test_trendtracker_backtest_ignores_workflow_risk_spacing() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker-backtest",
        name="TrendTracker Backtest",
        executionProfile={"mode": "backtest", "symbol": "MNQ", "timeframe": "5m"},
    )
    context = type(
        "Context",
        (),
        {
            "workflow": workflow,
            "variables": {
                "runtimeMode": "backtest",
                "symbol": "MNQ",
                "__runtimeSignalState__": {"signals": []},
            },
        },
    )()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={
            "strategyType": "trendtracker_2_pro",
            "signalPolicy": {"minStars": 4},
        },
    )
    bars = _bars_through_latest_trendtracker_signal(_build_bars(300), dict(node.config))

    decision = engine._evaluate_trendtracker_rule(
        node=node,
        bars=bars,
        latest={},
        context=context,  # type: ignore[arg-type]
    )

    assert decision["action"] == "BUY"
    assert decision["reason"] == "trendtracker_buy_qualified"


@pytest.mark.asyncio
async def test_second_phase_nodes_can_run_news_sentiment_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-news-sentiment",
        name="News Sentiment Workflow",
        category="analysis",
        nodes=[
            StrategyStudioWorkflowNode(nodeId="news", type="content.news_fetch", title="News", config={}),
            StrategyStudioWorkflowNode(nodeId="sentiment", type="analysis.news_sentiment", title="Sentiment", config={}),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="news", toNodeId="sentiment", toInputKey="content", fromPath="$"),
        ],
        outputNodeId="sentiment",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflow=workflow,
            inputs={
                "news": [
                    {"title": "Strong growth beat expectations", "summary": "Bullish demand and upgrade cycle"},
                    {"title": "Market surge continues", "summary": "Momentum stays strong"},
                ]
            },
        )
    )

    assert response.run.status == "completed"
    assert response.run.output["type"] == "analysis_result"
    assert response.run.output["data"]["sentiment"] == "positive"


@pytest.mark.asyncio
async def test_second_phase_nodes_can_run_symbol_screener_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-symbol-screener",
        name="Symbol Screener Workflow",
        category="selection",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(nodeId="features", type="feature.indicator_pack", title="Features", config={}),
            StrategyStudioWorkflowNode(nodeId="news", type="content.news_fetch", title="News", config={}),
            StrategyStudioWorkflowNode(nodeId="analysis", type="analysis.market_regime", title="Regime", config={}),
            StrategyStudioWorkflowNode(nodeId="ranker", type="selector.symbol_ranker", title="Ranker", config={}),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="analysis", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="news", toNodeId="analysis", toInputKey="content", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="features", toNodeId="ranker", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="analysis", toNodeId="ranker", toInputKey="analysis", fromPath="$"),
        ],
        outputNodeId="ranker",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflow=workflow,
            inputs={
                "bars": _build_bars(),
                "news": [{"title": "Momentum stays strong", "summary": "Bullish breadth and growth remain intact"}],
            },
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert response.run.output["type"] == "selection_result"
    assert response.run.output["data"]["candidates"]


@pytest.mark.asyncio
async def test_market_bars_edges_are_normalized_to_data_bars_on_load(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-normalize-bars",
            "name": "Normalize Bars",
            "nodes": [
                {"nodeId": "bars", "type": "input.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.rows"},
            ],
            "outputNodeId": "features",
        }
    )

    assert workflow.edges[0].from_path == "$.data.bars"
    assert workflow.output_node_id == "features"


@pytest.mark.asyncio
async def test_validate_workflow_rejects_non_data_root_from_source_nodes(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-invalid-source-path",
            "name": "Invalid Source Path",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
            "outputNodeId": "signals",
        }
    )

    validation = service.validate_workflow(StrategyStudioWorkflowValidateRequest(workflow=workflow))

    assert validation.ok is False
    assert any(
        issue.path == "edges[0].toInputKey" and "expects feature_set" in issue.message and "market_bars" in issue.message
        for issue in validation.issues
    )


@pytest.mark.asyncio
async def test_validate_preset_normalizes_legacy_source_binding_shorthand(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    yaml_payload = """
presetId: invalid_source_binding
name: Invalid Source Binding
workflow:
  workflowId: wf-invalid-source-binding
  name: Invalid Source Binding
  nodes:
    - nodeId: bars
      type: source.market_bars
      title: Bars
      config:
        symbol: MNQ
        timeframe: 5m
        lookbackBars: 200
    - nodeId: decision
      type: decision.coded_signal
      title: Decision
      config:
        entryFunction: generate_signal
        sourceCode: |
          def generate_signal(inputs, config, helpers):
              return {"action": "BUY", "symbol": "MNQ", "confidence": 0.5, "reason": "test"}
    - nodeId: signals
      type: execution.trade_signal_batch
      title: Signals
      config: {}
  edges:
    - fromNodeId: bars
      toNodeId: decision
      toInputKey: bars
      fromPath: data
    - fromNodeId: decision
      toNodeId: signals
      toInputKey: decision
      fromPath: $
  outputNodeId: signals
"""

    validation = service.validate_preset(
        StrategyStudioPresetValidateRequest(contentType="yaml", content=yaml_payload)
    )

    assert validation.ok is True
    assert validation.normalized_preset is not None
    assert validation.normalized_preset.workflow.edges[0].from_path == "$.data.bars"


@pytest.mark.asyncio
async def test_workflow_definition_infers_trade_signal_output_defaults() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-infer-output",
            "name": "Infer Output",
            "nodes": [
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
        }
    )

    assert workflow.output_node_id == "signals"
    assert workflow.output_contract.type == "trade_signal_batch"
    assert workflow.output_contract.publishable is True


@pytest.mark.asyncio
async def test_signal_rule_engine_supports_unwrapped_feature_payloads_and_strategy_specific_rules(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    response = await service.debug_run_node(
        "decision.signal_rule_engine",
        StrategyStudioNodeDebugRunRequest(
            config={
                "strategyType": "mnq_5m_buy_the_dip_mean_reversion",
                "direction": "long_only",
            },
            resolvedInputs={
                "features": {
                    "latest": {
                        "symbol": "MNQ",
                        "close": 100.0,
                        "hma": 103.0,
                        "rsi": 28.0,
                        "atr": 6.0,
                    }
                }
            },
        ),
    )

    assert response.status == "completed"
    assert response.output["data"]["symbol"] == "MNQ"
    assert response.output["data"]["action"] == "BUY"
    assert response.output["data"]["price"] == 100.0
