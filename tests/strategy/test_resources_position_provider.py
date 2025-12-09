import asyncio
import inspect
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.server.account import AccountPosition, AccountPositionsResponse
from src.strategy.orders_client import StrategyOrderExecutor
from src.strategy.resources import StrategyServiceResources


class _StubAccountClient:
    def __init__(self, response: AccountPositionsResponse) -> None:
        self._response = response
        self.calls = 0

    async def fetch_positions(self) -> AccountPositionsResponse:
        self.calls += 1
        return self._response


class _NeverSubmittingClient:
    def __init__(self) -> None:
        self.submissions: list[Any] = []

    async def submit_order(self, submission: Any) -> dict[str, Any]:
        self.submissions.append(submission)
        raise AssertionError("Order submission should not occur when risk blocks the order")


class _StrategyStub:
    def __init__(self, identifier: Any, name: str) -> None:
        self.identifier = identifier
        self.name = name
        self.description = name
        self.logger = logging.getLogger(f"strategy.{name}")
        self.runtime_telemetry = None
        self.runtime_config = None


class _RecordingOrdersClient:
    def __init__(self) -> None:
        self.submissions: list[Any] = []

    async def submit_order(self, submission: Any) -> dict[str, Any]:
        self.submissions.append(submission)
        return {"id": "ord-1", "status": "submitted"}


class _RecordingRiskManager:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def record_execution(self, strategy_id: Any, **payload: Any) -> None:
        self.calls.append((strategy_id, dict(payload)))


class _SingleMessageListener:
    def __init__(self, message: Any) -> None:
        self._message = message
        self._delivered = False

    def __aiter__(self) -> "_SingleMessageListener":
        return self

    async def __anext__(self) -> Any:
        if not self._delivered:
            self._delivered = True
            return self._message
        raise StopAsyncIteration

    async def aclose(self) -> None:  # pragma: no cover - compatibility hook
        return None


class _StubPubSubChannel:
    def __init__(self, message: Any) -> None:
        self.message = message
        self.channels: list[str] = []

    async def listen(self, channel: str) -> _SingleMessageListener:
        self.channels.append(channel)
        return _SingleMessageListener(self.message)


def _build_positions_response(
    position_value: float,
    *,
    unrealized: float | None = None,
    loss_duration: float | None = None,
) -> AccountPositionsResponse:
    position = AccountPosition(
        account="TEST",
        contract_id=1,
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        currency="USD",
        position=position_value,
        avg_cost=150.0,
        unrealized_pnl=unrealized,
        loss_duration=loss_duration,
    )
    return AccountPositionsResponse(
        account="TEST",
        currency="USD",
        updated_at=datetime.now(timezone.utc),
        positions=[position],
        count=1,
    )


@pytest.mark.asyncio
async def test_position_provider_supports_async_and_cache_behavior() -> None:
    response = _build_positions_response(2.0)
    account_client = _StubAccountClient(response)
    resources = StrategyServiceResources(account_client=account_client)

    provider = resources._create_position_provider()
    assert provider is not None

    first_result = provider("strategy-1", "AAPL")
    assert inspect.isawaitable(first_result)
    value = await first_result
    assert value == pytest.approx(2.0)
    assert account_client.calls == 1
    entry = resources._position_cache.get("AAPL")
    assert entry is not None
    assert getattr(entry, "position") == pytest.approx(2.0)
    alias_entry = resources._position_cache.get("strategy-1:AAPL")
    assert alias_entry is entry

    second_result = provider("strategy-1", "AAPL")
    assert not inspect.isawaitable(second_result)
    assert second_result == pytest.approx(2.0)
    assert account_client.calls == 1

    fallback_result = provider("AAPL")
    assert fallback_result == pytest.approx(2.0)
    assert account_client.calls == 1


@pytest.mark.asyncio
async def test_risk_logging_includes_non_zero_position_from_provider(caplog: pytest.LogCaptureFixture) -> None:
    response = _build_positions_response(3.5)
    account_client = _StubAccountClient(response)
    resources = StrategyServiceResources(account_client=account_client)
    provider = resources._create_position_provider()
    assert provider is not None

    resources.ingest_account_snapshot(
        {
            "metrics": {
                "positions": {
                    "AAPL": {"quantity": 3.5},
                }
            }
        }
    )

    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(StrategyRiskConfig(strategy_id=7, max_position=1.0))

    orders_client = _NeverSubmittingClient()
    executor = StrategyOrderExecutor(
        orders_client,
        risk_manager=risk_manager,
        position_provider=provider,
        position_snapshot_lookup=resources.snapshot_position,
    )

    strategy = _StrategyStub(identifier=7, name="risk-test")
    caplog.set_level(logging.INFO, logger=strategy.logger.name)

    order = {"symbol": "AAPL", "side": "BUY", "quantity": 1}
    await executor.handle_orders(strategy, [order])

    assert account_client.calls == 0
    assert not orders_client.submissions
    entry = resources._position_cache.get("AAPL")
    assert entry is not None
    assert getattr(entry, "position") == pytest.approx(3.5)

    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "strategy.risk.evaluated"
    ]
    assert records, "expected risk evaluation log entry"
    payload = records[-1].payload
    assert payload["position"] == pytest.approx(3.5)
    assert payload["position_source"] == "account_snapshot"
    assert payload["risk_status"] == "blocked"
    assert payload["reason"]


@pytest.mark.asyncio
async def test_start_position_subscriber_uses_prefixed_channel() -> None:
    from src.strategy_service.config import StrategyServiceSettings

    settings = StrategyServiceSettings(
        account_channel_prefix="qa.", account_positions_channel="custom.positions"
    )

    resources = StrategyServiceResources()
    resources.initialise(settings)

    class _CapturingSubscriber:
        def __init__(self) -> None:
            self.channels: list[str] = []

        async def start(self, channel: str) -> None:
            self.channels.append(channel)

    subscriber = _CapturingSubscriber()
    resources.position_subscriber = subscriber

    await resources.start_position_subscriber()

    assert subscriber.channels == ["qa.custom.positions"]


@pytest.mark.asyncio
async def test_start_position_subscriber_supports_legacy_channel() -> None:
    legacy_settings = SimpleNamespace(
        account_channel_prefix="legacy.",
        account_positions_channel=None,
        redis_positions_channel="legacy.positions",
    )

    resources = StrategyServiceResources()
    resources._settings = legacy_settings

    class _CapturingSubscriber:
        def __init__(self) -> None:
            self.channels: list[str] = []

        async def start(self, channel: str) -> None:
            self.channels.append(channel)

    subscriber = _CapturingSubscriber()
    resources.position_subscriber = subscriber

    await resources.start_position_subscriber()

    assert subscriber.channels == ["legacy.legacy.positions"]


@pytest.mark.asyncio
async def test_position_subscriber_updates_cache_and_risk_manager() -> None:
    message = {
        "positions": [
            {
                "symbol": "AAPL",
                "position": 5,
                "unrealized_pnl": 10,
                "loss_duration": 15,
                "loss_started_at": "2024-05-30T15:30:00Z",
            }
        ]
    }
    pubsub = _StubPubSubChannel(message)
    from src.strategy_service.config import StrategyServiceSettings

    strategy_id = "strategy-1"
    resources = StrategyServiceResources(pubsub_channel=pubsub)
    settings = StrategyServiceSettings(account_channel_prefix="acct.")
    resources.initialise(settings)
    resources._strategies_by_symbol = {"AAPL": {strategy_id}}

    risk_manager = _RecordingRiskManager()
    resources.risk_manager = risk_manager
    resources.position_subscriber = resources._create_position_subscriber()

    await resources.start_position_subscriber()
    listener_task = resources.position_subscriber._listener_task
    assert listener_task is not None
    await asyncio.wait_for(listener_task, timeout=0.1)

    entry = resources._position_cache.get("AAPL")
    assert entry is not None
    assert getattr(entry, "position") == pytest.approx(5.0)
    assert getattr(entry, "unrealized_pnl") == pytest.approx(10.0)
    assert getattr(entry, "loss_duration") == pytest.approx(15.0)

    alias_entry = resources._position_cache.get("strategy-1:AAPL")
    assert alias_entry is entry

    assert pubsub.channels == ["acct.account.positions"]
    assert risk_manager.calls == [
        (
            strategy_id,
            {
                "symbol": "AAPL",
                "net_position": 5.0,
                "unrealized_pnl": 10.0,
                "loss_duration": 15.0,
            },
        )
    ]


@pytest.mark.asyncio
async def test_unrealized_pnl_sign_correction_and_risk_update() -> None:
    message = {
        "positions": [
            {
                "symbol": "NQZ5",
                "sec_type": "FUT",
                "position": 1,
                "avg_cost": 18000,
                "mark_price": 17900,
                "unrealized_pnl": 200,
            }
        ]
    }
    pubsub = _StubPubSubChannel(message)
    from src.strategy_service.config import StrategyServiceSettings

    strategy_id = "s-nq"
    resources = StrategyServiceResources(pubsub_channel=pubsub)
    settings = StrategyServiceSettings(account_channel_prefix="acct.")
    resources.initialise(settings)
    resources._strategies_by_symbol = {"NQ": {strategy_id}}

    risk_manager = _RecordingRiskManager()
    resources.risk_manager = risk_manager
    resources.position_subscriber = resources._create_position_subscriber()

    await resources.start_position_subscriber()
    listener_task = resources.position_subscriber._listener_task
    assert listener_task is not None
    await asyncio.wait_for(listener_task, timeout=0.1)

    entry = resources._position_cache.get("NQ")
    assert entry is not None
    assert getattr(entry, "position") == pytest.approx(1.0)
    assert getattr(entry, "unrealized_pnl") < 0.0

    assert risk_manager.calls
    _, payload = risk_manager.calls[-1]
    assert payload["symbol"] == "NQ"
    assert payload["net_position"] == pytest.approx(1.0)
    assert payload["unrealized_pnl"] < 0.0


@pytest.mark.asyncio
async def test_equivalent_root_mapping_micro_and_standard() -> None:
    message = {
        "positions": [
            {
                "symbol": "MNQZ5",
                "sec_type": "FUT",
                "position": 2,
                "avg_cost": 18000,
                "mark_price": 17900,
            }
        ]
    }
    pubsub = _StubPubSubChannel(message)
    from src.strategy_service.config import StrategyServiceSettings

    strategy_id = "s-nq"
    resources = StrategyServiceResources(pubsub_channel=pubsub)
    settings = StrategyServiceSettings(account_channel_prefix="acct.")
    resources.initialise(settings)
    resources._strategies_by_symbol = {"NQ": {strategy_id}}

    risk_manager = _RecordingRiskManager()
    resources.risk_manager = risk_manager
    resources.position_subscriber = resources._create_position_subscriber()

    await resources.start_position_subscriber()
    listener_task = resources.position_subscriber._listener_task
    assert listener_task is not None
    await asyncio.wait_for(listener_task, timeout=0.1)

    assert risk_manager.calls
    sid, payload = risk_manager.calls[-1]
    assert sid == strategy_id
    assert payload["symbol"] == "MNQ"
    assert payload["net_position"] == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_warn_when_stop_handler_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    from src.strategy_service.config import StrategyServiceSettings

    caplog.set_level(logging.WARNING, logger="src.strategy.resources")

    resources = StrategyServiceResources()
    settings = StrategyServiceSettings()
    resources.initialise(settings)
    resources.position_subscriber = resources._create_position_subscriber()

    await resources.start_position_subscriber()
    records = [
        r for r in caplog.records if getattr(r, "event", None) == "strategy.risk.stop_handler_unavailable"
    ]
    assert records, "expected stop handler unavailable warning"

def test_initialise_creates_account_client_and_subscriber(monkeypatch) -> None:
    from src.strategy_service.config import StrategyServiceSettings

    monkeypatch.setenv("DATA_LAYER_MODE", "legacy")
    pubsub = _StubPubSubChannel(message={})
    resources = StrategyServiceResources(pubsub_channel=pubsub)
    resources.redis_manager = SimpleNamespace()

    settings = StrategyServiceSettings(
        account_service_base_url="http://accounts.local/api/",
        account_service_timeout=12.5,
        account_channel_prefix="acct.",
        account_positions_channel="positions",
    )

    resources.initialise(settings)

    account_client = resources.account_client
    assert account_client is not None
    assert account_client.base_url == "http://accounts.local/api"
    assert getattr(account_client, "_timeout", None) == pytest.approx(12.5)

    subscriber = resources.position_subscriber
    assert subscriber is not None
    assert getattr(subscriber, "pubsub", None) is pubsub


@pytest.mark.asyncio
async def test_protective_stop_submits_order_on_loss_breach() -> None:
    from src.strategy_service.config import StrategyServiceSettings
    from src.strategy.resources import ProtectiveStopHandler

    settings = StrategyServiceSettings(
        orders_service_base_url="http://127.0.0.1:8103",
        account_channel_prefix="acct.",
    )
    resources = StrategyServiceResources()
    resources.initialise(settings)

    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(
        StrategyRiskConfig(strategy_id="s-nq", max_unrealized_loss=200.0)
    )
    resources.risk_manager = risk_manager

    orders_client = _RecordingOrdersClient()
    resources.orders_client = orders_client
    handler = ProtectiveStopHandler(
        risk_manager,
        orders_client,
        metadata_provider=resources._strategy_metadata_payload,
    )
    risk_manager.set_stop_handler(handler)

    await risk_manager.record_execution(
        "s-nq",
        symbol="NQ",
        net_position=1.0,
        unrealized_pnl=-1900.0,
    )

    assert orders_client.submissions, "expected protective stop submission"
    submission = orders_client.submissions[-1]
    assert getattr(submission, "order_type").value == "MKT"
    assert getattr(submission, "side").value == "SELL"
    assert getattr(submission, "symbol") == "NQ"
    assert getattr(submission, "quantity") == pytest.approx(1.0)
