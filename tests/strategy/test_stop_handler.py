from __future__ import annotations

import pytest

from src.orders.models import OrderSide
from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import ProtectiveStopHandler, StrategyServiceResources


class _StubOrdersClient:
    def __init__(self) -> None:
        self.submissions = []

    async def submit_order(self, submission):
        self.submissions.append(submission)
        return {"id": "ok"}


@pytest.mark.asyncio
async def test_protective_stop_handler_flattens_position() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id="alpha"))
    client = _StubOrdersClient()
    handler = ProtectiveStopHandler(manager, client)

    await manager.record_execution("alpha", symbol="ES", net_position=3.0)
    await handler.trigger_stop("alpha", "ES", "loss_breach")

    assert len(client.submissions) == 1
    submission = client.submissions[0]
    assert submission.symbol == "ES"
    assert submission.side is OrderSide.SELL
    assert submission.quantity == pytest.approx(3.0)
    assert "risk.unrealized_loss_threshold" in submission.notes


@pytest.mark.asyncio
async def test_resources_wire_stop_handler_for_loss_breach() -> None:
    manager = StrategyRiskManager()
    client = _StubOrdersClient()
    resources = StrategyServiceResources(
        risk_manager=manager,
        orders_client=client,
    )

    resources.initialise()

    manager.register_strategy(
        StrategyRiskConfig(strategy_id="beta", max_unrealized_loss=25.0)
    )

    await manager.record_execution(
        "beta",
        symbol="NQ",
        net_position=1.5,
        realized_pnl=-15.0,
        unrealized_pnl=-30.0,
    )

    assert len(client.submissions) == 1
    first = client.submissions[0]
    assert first.side is OrderSide.SELL
    assert first.quantity == pytest.approx(1.5)

    await manager.record_execution(
        "beta",
        symbol="NQ",
        net_position=1.5,
        realized_pnl=-18.0,
        unrealized_pnl=-10.0,
    )
    assert len(client.submissions) == 1

    await manager.record_execution("beta", symbol="NQ", net_position=0.0)

    await manager.record_execution(
        "beta",
        symbol="NQ",
        net_position=-2.0,
        realized_pnl=-20.0,
        unrealized_pnl=-28.0,
    )

    # 在去重窗口内不会重复提交
    assert len(client.submissions) == 1


@pytest.mark.asyncio
async def test_protective_stop_handler_applies_contract_metadata() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id="gamma"))
    client = _StubOrdersClient()

    def metadata_provider(strategy_id: str) -> dict[str, str]:
        assert strategy_id == "gamma"
        return {
            "sec_type": "FUT",
            "exchange": "CME",
            "localSymbol": "MESZ4",
            "tradingClass": "MES",
            "multiplier": "5",
            "lastTradeDateOrContractMonth": "20241213",
            "strategy_name": "Gamma Futures",
        }

    handler = ProtectiveStopHandler(
        manager,
        client,
        metadata_provider=metadata_provider,
    )

    await manager.record_execution("gamma", symbol="MES", net_position=-2.0)
    await handler.trigger_stop("gamma", "MES", "forced_flatten")

    assert len(client.submissions) == 1
    submission = client.submissions[0]
    assert submission.side is OrderSide.BUY
    assert submission.quantity == pytest.approx(2.0)
    assert submission.sec_type == "FUT"
    assert submission.exchange == "CME"
    assert submission.local_symbol == "MESZ4"
    assert submission.trading_class == "MES"
    assert submission.multiplier == "5"
    assert submission.last_trade_date == "20241213"
    assert submission.strategy_name == "Gamma Futures"


@pytest.mark.asyncio
async def test_protective_stop_handler_skips_suspended_strategy() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id="delta"))
    await manager.record_execution("delta", symbol="CL", net_position=2.0)
    await manager.suspend_strategy("delta")
    state = manager.current_state("delta")
    assert state is not None and state["suspended"] is True

    client = _StubOrdersClient()
    handler = ProtectiveStopHandler(manager, client)

    await handler.trigger_stop("delta", "CL", "loss_duration_breach")

    assert not client.submissions


@pytest.mark.asyncio
async def test_protective_stop_handler_uses_configured_strategy_name() -> None:
    manager = StrategyRiskManager()
    client = _StubOrdersClient()
    resources = StrategyServiceResources(risk_manager=manager, orders_client=client)

    resources.initialise()

    config = StrategyConfigModel(
        id=3,
        strategy_type="demo",
        title="Alpha Strategy",
        description="Alpha Strategy（均值回归策略）",
    )
    resources._strategy_configs["Alpha Strategy"] = config
    resources._index_strategy_config(config)
    assert resources.get_strategy_config(3) is config
    payload = resources._strategy_metadata_payload("Alpha Strategy")
    assert payload["strategy_name"] == "Alpha Strategy"
    assert payload["strategy_description"] == "Alpha Strategy（均值回归策略）"

    manager.register_strategy(StrategyRiskConfig(strategy_id=3))
    await manager.record_execution(3, symbol="MES", net_position=1.0)

    handler = resources.stop_handler
    assert handler is not None

    await handler.trigger_stop(3, "MES", "loss_duration_breach")

    assert len(client.submissions) == 1
    submission = client.submissions[0]
    assert submission.strategy_name == "Alpha Strategy"


class _StubRedisClient:
    def __init__(self, results: list[bool]) -> None:
        self._results = list(results)
        self._idx = 0

    async def set(self, *args, **kwargs):  # nx=True, ex=30
        if self._idx < len(self._results):
            result = self._results[self._idx]
            self._idx += 1
            return result
        return False


class _StubRedisManager:
    def __init__(self, client: _StubRedisClient) -> None:
        self._client = client

    async def get_client(self):
        return self._client


@pytest.mark.asyncio
async def test_protective_stop_handler_dedup_with_redis_lock() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id="theta"))
    client = _StubOrdersClient()

    # First call acquires lock (True); second call sees lock (False) and is suppressed
    redis_client = _StubRedisClient([True, False])
    redis_manager = _StubRedisManager(redis_client)
    handler = ProtectiveStopHandler(manager, client, redis_manager=redis_manager)

    await manager.record_execution("theta", symbol="MNQ", net_position=1.0)
    await handler.trigger_stop("theta", "MNQ", "loss_breach")
    await handler.trigger_stop("theta", "MNQ", "loss_duration_breach")

    assert len(client.submissions) == 1


@pytest.mark.asyncio
async def test_strategy_risk_manager_mutex_loss_vs_duration() -> None:
    manager = StrategyRiskManager()
    client = _StubOrdersClient()
    resources = StrategyServiceResources(risk_manager=manager, orders_client=client)
    resources.initialise()

    manager.register_strategy(
        StrategyRiskConfig(strategy_id="omega", max_unrealized_loss=50.0, stop_timeout=60.0)
    )

    # Simultaneously breach loss threshold and duration threshold
    await manager.record_execution(
        "omega",
        symbol="NQ",
        net_position=1.0,
        unrealized_pnl=-60.0,
        loss_duration=120.0,
    )

    # Only one order should be submitted (loss breach takes precedence)
    assert len(client.submissions) == 1

    # Subsequent evaluation in same breached state should not submit another order
    await manager.record_execution(
        "omega",
        symbol="NQ",
        net_position=1.0,
        unrealized_pnl=-55.0,
        loss_duration=180.0,
    )
    assert len(client.submissions) == 1
