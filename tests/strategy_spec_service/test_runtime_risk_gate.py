from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.common.market_data.api import MarketDataServiceResponseError
from src.server.risk import OrderEvaluationResponse
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine


class _FakeRepository:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.runtime_state: dict = {}

    async def get_position_group_by_key(self, _key: str):
        return {"position_group_id": 7}

    async def runtime_event_exists(self, **_kwargs):
        return False

    async def record_event(self, **payload):
        self.events.append(payload)

    async def update_position_group_snapshot(self, *_args, **_kwargs):
        return None

    async def update_deployment_runtime(self, _deployment_id: int, *, runtime_state=None, **_kwargs):
        if runtime_state is not None:
            self.runtime_state = runtime_state
        return None

    async def list_deployments(self):
        return []


class _FakeRiskClient:
    def __init__(self, permitted: bool, reason: str | None = None) -> None:
        self.permitted = permitted
        self.reason = reason
        self.requests = []

    async def evaluate_order(self, payload):
        self.requests.append(payload)
        return OrderEvaluationResponse(permitted=self.permitted, reason=self.reason, events=())


class _FakeOrdersClient:
    def __init__(self) -> None:
        self.intents = []

    async def submit_order_intent(self, payload):
        self.intents.append(payload)
        order = SimpleNamespace(
            id=91,
            filled_quantity=1.0,
            quantity=1.0,
            realized_pnl=None,
            unrealized_pnl=None,
        )
        return SimpleNamespace(order=order)


class _RuntimeTriggerRepository(_FakeRepository):
    def __init__(self, deployment: dict) -> None:
        super().__init__()
        self.deployment = deployment

    async def get_deployment(self, deployment_id: int):
        if int(self.deployment["deployment_id"]) != int(deployment_id):
            return None
        return self.deployment

    async def update_deployment_runtime(
        self,
        deployment_id: int,
        *,
        status=None,
        run_id=None,
        runtime_state=None,
        subscription_bindings=None,
        heartbeat_at=None,
    ):
        if int(self.deployment["deployment_id"]) != int(deployment_id):
            return None
        if status is not None:
            self.deployment["status"] = status
        if run_id is not None:
            self.deployment["run_id"] = run_id
        if runtime_state is not None:
            self.deployment["runtime_state"] = runtime_state
        if subscription_bindings is not None:
            self.deployment["subscription_bindings"] = subscription_bindings
        if heartbeat_at is not None:
            self.deployment["last_heartbeat_at"] = heartbeat_at.isoformat()
        return self.deployment

    async def list_orders_for_spec(self, **_kwargs):
        return []


class _ResumeRepository(_FakeRepository):
    def __init__(self, deployments: list[dict]) -> None:
        super().__init__()
        self.deployments = deployments

    async def list_deployments(self):
        return list(self.deployments)


class _FakeMarketDataClient:
    def __init__(self, latest_by_subscription: dict[str, datetime | None]) -> None:
        self.latest_by_subscription = latest_by_subscription
        self.calls: list[tuple[str, str | None]] = []

    async def fetch_latest_bar(self, symbol: str, *, subscription_id: str | None = None, force_refresh: bool = False):
        self.calls.append((symbol, subscription_id))
        return SimpleNamespace(
            timestamp=self.latest_by_subscription.get(str(subscription_id or "")),
            symbol=symbol,
            subscription_id=subscription_id,
            force_refresh=force_refresh,
        )


class _SlowHistoricalMarketDataClient:
    async def fetch_historical(self, **_kwargs):
        await asyncio.sleep(0.05)
        return SimpleNamespace(items=[])


class _BrokenHistoricalMarketDataClient:
    async def fetch_historical(self, **_kwargs):
        raise RuntimeError("boom")


def _bundle_stub() -> SimpleNamespace:
    return SimpleNamespace(
        normalized_spec=SimpleNamespace(
            risk_management_spec=SimpleNamespace(strategy_rules=[]),
        )
    )


@pytest.mark.asyncio
async def test_load_cached_history_snapshot_logs_warning_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("src.strategy_spec_service.service._MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS", 0.01)
    service = StrategySpecService(market_data_client=_SlowHistoricalMarketDataClient())

    with caplog.at_level(logging.WARNING, logger="src.strategy_spec_service.service"):
        result = await service._load_cached_history_snapshot({"symbol": "MNQ", "timeframe": "5m"})

    assert result is None
    assert "Timed out loading cached historical bars for MNQ 5m after 0.01s" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_load_cached_history_snapshot_logs_exception_on_unexpected_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = StrategySpecService(market_data_client=_BrokenHistoricalMarketDataClient())

    with caplog.at_level(logging.ERROR, logger="src.strategy_spec_service.service"):
        result = await service._load_cached_history_snapshot({"symbol": "MNQ", "timeframe": "5m"})

    assert result is None
    assert "Failed to load cached historical bars for MNQ 5m" in caplog.text
    assert any(record.exc_info for record in caplog.records if record.levelno >= logging.ERROR)


@pytest.mark.asyncio
async def test_runtime_order_is_blocked_when_risk_service_rejects() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(False, "Projected position 302.00 exceeds net limit 50.00")
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy", "symbol": "SPY", "timestamp": "2026-05-14T12:00:00Z"}]},
        )

    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="SPY", timeframe="1h"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]

    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Stock Swing Trend Breakout Research",
        "runtime_override": {},
        "symbol_override": "SPY",
    }

    await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())

    assert len(risk_client.requests) == 1
    assert orders_client.intents == []
    assert any(event["event_name"] == "order.submit_blocked" for event in repository.events)


@pytest.mark.asyncio
async def test_runtime_order_intent_carries_strategy_name_for_display() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy", "symbol": "SPY", "timestamp": "2026-05-14T12:00:00Z"}]},
        )

    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="SPY", timeframe="1h"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]

    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Stock Swing Trend Breakout Research",
        "runtime_override": {},
        "symbol_override": "SPY",
    }

    await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())

    assert len(orders_client.intents) == 1
    metadata = orders_client.intents[0]["metadata"]
    assert metadata["strategyName"] == "Stock Swing Trend Breakout Research v2"


@pytest.mark.asyncio
async def test_runtime_loop_executes_only_when_new_bar_arrives() -> None:
    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "TrendTracker 2.0 Pro MNQ 5m Research Workflow",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ:bars:5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _FakeMarketDataClient(
        {"MNQ|bar_5m": datetime(2026, 5, 19, 1, 5, tzinfo=timezone.utc)}
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": []},
        )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(3)
    await service._run_deployment_once(3)

    assert len(workflow_runs) == 1
    assert workflow_runs[0]["timeframe"] == "5m"
    assert workflow_runs[0]["eventTimestamp"] == "2026-05-19T01:05:00+00:00"

    market_data_client.latest_by_subscription["MNQ|bar_5m"] = datetime(
        2026, 5, 19, 1, 10, tzinfo=timezone.utc
    )
    await service._run_deployment_once(3)

    assert len(workflow_runs) == 2
    assert workflow_runs[1]["eventTimestamp"] == "2026-05-19T01:10:00+00:00"
    assert repository.deployment["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ:bars:5m": "2026-05-19T01:10:00+00:00"
    }


@pytest.mark.asyncio
async def test_runtime_loop_skips_startup_when_latest_bar_is_not_available() -> None:
    deployment = {
        "deployment_id": 8,
        "package_id": 8,
        "version_id": 8,
        "package_key": "pkg-key",
        "package_name": "No Latest Bar Yet",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ:bars:5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(
        repository=repository,
        market_data_client=SimpleNamespace(),
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    async def _fetch_latest_bar(*_args, **_kwargs):
        raise MarketDataServiceResponseError(404, "No bar data available for symbol")

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(status="completed", error=None, output={"signals": []})

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )
    service._market_data_client.fetch_latest_bar = _fetch_latest_bar  # type: ignore[attr-defined]

    await service._run_deployment_once(8)
    assert workflow_runs == [{"symbol": "MNQ", "timeframe": "5m"}]
    assert repository.deployment["runtime_state"].get("lastProcessedBarTimestamps") is None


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

    assert StrategySpecService._extract_signal_list(output) == [
        {
            "symbol": "MNQ",
            "action": "BUY",
            "timestamp": "2026-05-25T04:20:00+00:00",
        }
    ]
    assert StrategySpecService._extract_runtime_signal_list(output) == []


@pytest.mark.asyncio
async def test_resume_running_deployments_continues_after_single_failure() -> None:
    repository = _ResumeRepository(
        [
            {"deployment_id": 7, "status": "running"},
            {"deployment_id": 8, "status": "running"},
            {"deployment_id": 9, "status": "stopped"},
        ]
    )
    service = StrategySpecService(repository=repository)

    resumed: list[int] = []

    async def _ensure_runtime_projection(deployment: dict):
        deployment_id = int(deployment["deployment_id"])
        if deployment_id == 7:
            raise RuntimeError("event insert failed")
        return deployment

    async def _ensure_market_data_subscriptions(deployment: dict):
        resumed.append(int(deployment["deployment_id"]))

    async def _ensure_runtime_task(deployment_id: int):
        resumed.append(deployment_id * 100)

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]
    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]

    await service.resume_running_deployments()

    assert resumed == [8, 800]


@pytest.mark.asyncio
async def test_runtime_projection_events_emit_explicit_occurred_at() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository)

    async def _project_order_events(**_kwargs):
        return None

    service._project_order_events = _project_order_events  # type: ignore[method-assign]

    await service._ensure_runtime_events_for_deployment(
        deployment={
            "deployment_id": 7,
            "package_id": 6,
            "version_id": 6,
            "status": "running",
        },
        bundle=SimpleNamespace(),
        run_id="spec-deployment-7",
        subscription_bindings=[
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
        heartbeat_at=datetime(2026, 5, 26, 1, 2, 3, tzinfo=timezone.utc),
    )

    assert len(repository.events) == 2
    assert all(event.get("occurred_at") == "2026-05-26T01:02:03+00:00" for event in repository.events)
