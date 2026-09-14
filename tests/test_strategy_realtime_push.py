import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.strategy.orders_client import OrdersEventBridge
from src.strategy.repository import StrategyRiskSettingsRecord
from src.strategy.base import StrategyError
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import StrategyServiceResources, _record_to_risk_config
import src.risk.strategy_manager as strategy_manager_module


def test_invalid_persisted_strategy_does_not_block_other_strategies(monkeypatch) -> None:
    invalid = StrategyConfigModel(
        id=1,
        strategy_type="five_minute_momentum",
        title="invalid",
        parameters={"ema_touch_lookback": 12},
    )
    valid = StrategyConfigModel(
        id=2,
        strategy_type="five_minute_momentum",
        title="valid",
    )

    class _Record:
        def __init__(self, config):
            self.config = config

        def to_config(self):
            return self.config

    class _Repository:
        async def list(self):
            return [_Record(invalid), _Record(valid)]

    class _Registry:
        def create_instance(self, config):
            if config.id == 1:
                raise StrategyError("Parameter 'ema_touch_lookback' must be <= 6")
            return SimpleNamespace(name=config.title)

    class _Manager:
        def __init__(self):
            self.registered = []
            self.strategies = {}

        def register(self, strategy, *, auto_start):
            self.registered.append((strategy.name, auto_start))
            self.strategies[strategy.name] = strategy

        def get(self, name):
            return self.strategies[name]

    async def _no_refresh(self):
        return None

    monkeypatch.setattr(StrategyServiceResources, "refresh_risk_settings", _no_refresh)
    manager = _Manager()
    resources = StrategyServiceResources(
        manager=manager,  # type: ignore[arg-type]
        registry=_Registry(),  # type: ignore[arg-type]
        repository=_Repository(),  # type: ignore[arg-type]
    )

    loaded = asyncio.run(resources.load_persisted_strategies())

    assert loaded == ["valid"]
    assert manager.registered == [("valid", False)]


def test_loss_threshold_unset_warning_logged_once_per_position_cycle(monkeypatch) -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=4, max_unrealized_loss=None)
    )

    captured: list[dict[str, object]] = []

    def _capture_warning(message: str, *args: object, **kwargs: object) -> None:
        captured.append(
            {
                "message": message,
                "extra": kwargs.get("extra"),
            }
        )

    monkeypatch.setattr(strategy_manager_module._LOGGER, "warning", _capture_warning)

    async def _run() -> None:
        await manager.record_execution(
            4,
            symbol="MES",
            net_position=-2.0,
            unrealized_pnl=58.76,
        )
        await manager.record_execution(
            4,
            symbol="MES",
            net_position=-2.0,
            unrealized_pnl=58.76,
        )
        await manager.record_execution(
            4,
            symbol="MES",
            net_position=0.0,
            unrealized_pnl=0.0,
        )
        await manager.record_execution(
            4,
            symbol="MES",
            net_position=-1.0,
            unrealized_pnl=12.5,
        )

    asyncio.run(_run())

    events = [
        item
        for item in captured
        if isinstance(item.get("extra"), dict)
        and item["extra"].get("event") == "strategy.risk.loss_threshold_unset"
    ]
    assert len(events) == 2


def test_strategy_risk_settings_no_longer_map_loss_controls_to_strategy_manager() -> None:
    record = StrategyRiskSettingsRecord(
        id=1,
        strategy_ref_id=22,
        max_position=3,
        forbid_pyramiding=True,
        loss_threshold=200.0,
        loss_duration_minutes=15,
        notify_on_breach=True,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    config = _record_to_risk_config(record)

    assert config.max_position == 3.0
    assert config.max_trade_quantity == 3.0
    assert config.allow_add_ons is False
    assert config.max_unrealized_loss is None
    assert config.stop_timeout is None


def test_refresh_risk_settings_does_not_default_unrealized_loss_to_strategy_manager(
    monkeypatch,
) -> None:
    class _FakeManager:
        def iter_strategies(self):
            return [
                SimpleNamespace(
                    name="trend-coded-signal",
                    active=True,
                    runtime_config=SimpleNamespace(schedule=None),
                )
            ]

    class _FakeRiskRepository:
        async def list(self):
            return []

    resources = StrategyServiceResources(
        manager=_FakeManager(),  # type: ignore[arg-type]
        risk_repository=_FakeRiskRepository(),  # type: ignore[arg-type]
        risk_manager=StrategyRiskManager(),
    )
    monkeypatch.setattr(
        StrategyServiceResources,
        "_resolve_strategy_risk_identifier",
        lambda self, strategy: 22,
    )
    monkeypatch.setattr(
        StrategyServiceResources,
        "_refresh_risk_symbol_index",
        lambda self: None,
    )

    async def _noop_retry(self) -> None:
        return None

    monkeypatch.setattr(
        StrategyServiceResources,
        "_maybe_retry_position_subscriber",
        _noop_retry,
    )

    asyncio.run(resources.refresh_risk_settings())

    config = resources.risk_manager._configs[22]
    assert config.max_unrealized_loss is None
    assert config.stop_timeout is None


class _FakePubSub:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message: dict[str, object]) -> int:
        self.published.append((channel, message))
        return 1

    async def listen(self, channel: str):  # pragma: no cover - not used in this test
        raise AssertionError(f"Unexpected listen call: {channel}")


class _FakePerformanceService:
    def __init__(self) -> None:
        self.updated: list[object] = []

    async def update_on_fill(self, strategy_id: int | str, fill: object) -> None:
        self.updated.append((strategy_id, fill))

    async def get_realtime_metrics(self, strategy_id: int | str) -> dict[str, object]:
        return {"daily_pnl": 128.5, "daily_trades": 3}


def test_orders_fill_publishes_strategy_metric_update() -> None:
    pubsub = _FakePubSub()
    performance = _FakePerformanceService()
    bridge = OrdersEventBridge(
        pubsub=pubsub,  # type: ignore[arg-type]
        performance_service=performance,  # type: ignore[arg-type]
        status_channel="orders.status",
        fill_channel="orders.fill",
    )

    bridge._orders_by_id["ord-1"] = {
        "strategy_record_id": 13,
        "strategy_id": 13,
        "strategy_name": "test-strategy",
        "symbol": "MES",
        "side": "BUY",
    }

    async def _run() -> None:
        await bridge._handle_fill(
            {
                "id": "ord-1",
                "fill_delta": 1,
                "fill_price": 5012.25,
                "status": "filled",
                "timestamp": "2026-02-10T06:30:53+00:00",
            }
        )

    asyncio.run(_run())

    assert len(performance.updated) == 1
    metric_events = [
        message
        for channel, message in pubsub.published
        if channel == "strategy.metric"
    ]
    assert len(metric_events) == 1
    payload = metric_events[0]
    assert payload.get("strategy_id") == 13
    assert payload.get("period") == "day"
    assert payload.get("metrics") == {"daily_pnl": 128.5, "daily_trades": 3}


def test_orders_manual_fill_triggers_manual_intervention_event() -> None:
    pubsub = _FakePubSub()
    performance = _FakePerformanceService()
    captured: list[dict[str, object]] = []

    async def _on_manual(payload: dict[str, object]) -> None:
        captured.append(payload)

    bridge = OrdersEventBridge(
        pubsub=pubsub,  # type: ignore[arg-type]
        performance_service=performance,  # type: ignore[arg-type]
        status_channel="orders.status",
        fill_channel="orders.fill",
        manual_intervention_callback=_on_manual,
        manual_detection_enabled=True,
    )

    async def _run() -> None:
        await bridge._handle_fill(
            {
                "id": "manual-1",
                "strategy_id": 13,
                "strategy_name": "test-strategy",
                "symbol": "MES",
                "fill_delta": -1,
                "fill_price": 5011.0,
                "order_source": "MANUAL",
                "invoker_type": "ui",
                "timestamp": "2026-02-10T06:30:53+00:00",
            }
        )

    asyncio.run(_run())

    assert len(captured) == 1
    assert captured[0]["event"] == "strategy.intent.manual_intervention_detected"
    status_events = [
        message
        for channel, message in pubsub.published
        if channel == "strategy.status"
    ]
    assert len(status_events) == 1
    assert status_events[0]["event"] == "strategy.intent.manual_intervention_detected"


def test_risk_order_status_is_forwarded_to_risk_channel() -> None:
    pubsub = _FakePubSub()
    performance = _FakePerformanceService()
    bridge = OrdersEventBridge(
        pubsub=pubsub,  # type: ignore[arg-type]
        performance_service=performance,  # type: ignore[arg-type]
        status_channel="orders.status",
        fill_channel="orders.fill",
    )

    async def _run() -> None:
        await bridge._handle_status(
            {
                "id": "risk-1",
                "symbol": "MNQ",
                "side": "SELL",
                "status": "Cancelled",
                "order_source": "risk",
                "rule_id": "Exit Rule: Fixed Rr",
                "timestamp": "2026-02-10T06:30:53+00:00",
            }
        )

    asyncio.run(_run())

    risk_status_events = [
        message
        for channel, message in pubsub.published
        if channel == "risk.status"
    ]
    assert len(risk_status_events) == 1
    payload = risk_status_events[0]
    assert payload["event"] == "risk.order.status"
    assert payload["order_source"] == "risk"
    assert payload["rule_id"] == "Exit Rule: Fixed Rr"
    assert "strategy_id" not in payload
    assert "strategy" not in payload
