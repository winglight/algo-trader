from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore


class _BlockingMarketDataHelper:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.unblock = asyncio.Event()

    async def ensure_subscription(self, *args, **kwargs):
        self.entered.set()
        await self.unblock.wait()
        return SimpleNamespace(
            success=True,
            symbol_state="active",
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            bar_subscribers=[],
            historical_bars=[],
        )

    async def release_subscription(self, *args, **kwargs):
        return SimpleNamespace(
            success=True,
            error=None,
            symbol_state="active",
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            bar_subscribers=[],
        )


@pytest.mark.asyncio
async def test_market_data_refresh_does_not_block_list_rules() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="mes:strategy_exit:1",
            symbol="MES",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"t1","exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr","atr_timeframe":"5m"}',
        )
    )
    helper = _BlockingMarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    refresh_task = asyncio.create_task(service.refresh_market_data_subscriptions())
    await asyncio.wait_for(helper.entered.wait(), timeout=1.0)

    rules = await asyncio.wait_for(service.list_rules(), timeout=0.2)
    assert any(rule.id == "mes:strategy_exit:1" for rule in rules)

    helper.unblock.set()
    await asyncio.wait_for(refresh_task, timeout=1.0)


@pytest.mark.asyncio
async def test_startup_does_not_block_on_market_data_subscription_sync() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="mes:strategy_exit:1",
            symbol="MES",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr","atr_timeframe":"5m"}',
        )
    )
    helper = _BlockingMarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    await asyncio.wait_for(service.startup(), timeout=0.2)

    assert not helper.entered.is_set()


@pytest.mark.asyncio
async def test_refresh_subscribes_positions_for_latest_price() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None, frozenset[str]]] = []
            self.release_calls: list[tuple[str, str | None]] = []

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append((symbol, timeframe, frozenset(kwargs.get("streams") or ())))
            return SimpleNamespace(
                success=True,
                symbol_state="active",
                subscribers=[],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[],
                bar_subscribers=[],
                historical_bars=[],
            )

        async def release_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.release_calls.append((symbol, timeframe))
            return SimpleNamespace(
                success=True,
                error=None,
                symbol_state="released",
                subscribers=[],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[],
                bar_subscribers=[],
            )

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "MNQ", "position": 1, "avg_cost": 24400.0}]}
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    service.engine.upsert_rule(
        RiskRule(
            id="spy:strategy_exit:1",
            symbol="SPY",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"t1","exit_mode":"fixed"}',
        )
    )
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.ensure_calls == [("MNQ", None, frozenset({"latest_price"}))]

    next_open = datetime.now(timezone.utc) + timedelta(hours=1)
    service._market_data_subscription_open = lambda _symbol, _now=None: (False, next_open)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.ensure_calls == [("MNQ", None, frozenset({"latest_price"}))]
    assert helper.release_calls == [("MNQ", None)]


@pytest.mark.asyncio
async def test_refresh_keeps_latest_price_subscription_for_multiple_contract_month_positions() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None, frozenset[str], bool]] = []

        async def list_subscriptions(self):
            return []

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append(
                (
                    symbol,
                    timeframe,
                    frozenset(kwargs.get("streams") or ()),
                    bool(kwargs.get("force_restart")),
                )
            )
            return SimpleNamespace(
                success=True,
                symbol_state="active",
                subscribers=[],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[{"owner_id": "risk-service"}],
                bar_subscribers=[],
                historical_bars=[],
            )

        async def release_subscription(self, *_args, **_kwargs):
            return SimpleNamespace(success=True, error=None)

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": 1,
                    "avg_cost": 24400.0,
                    "local_symbol": "MNQM6",
                    "contract_id": 3003,
                },
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": -2,
                    "avg_cost": 24650.0,
                    "local_symbol": "MNQU6",
                    "contract_id": 4004,
                },
            ]
        }
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True
    assert helper.ensure_calls == [
        ("MNQ", None, frozenset({"latest_price"}), True)
    ]


def test_position_market_data_refresh_only_triggers_when_targets_change() -> None:
    service = RiskService(RiskServiceSettings())
    calls: list[str] = []
    service._request_market_data_refresh = lambda: calls.append("refresh")  # type: ignore[method-assign]

    position = SimpleNamespace(symbol="MNQ", quantity=1.0)

    service.request_market_data_refresh_for_positions([position])
    service.request_market_data_refresh_for_positions([position])
    service.request_market_data_refresh_for_positions([])
    service.request_market_data_refresh_for_positions([])

    assert calls == ["refresh", "refresh"]


@pytest.mark.asyncio
async def test_refresh_forces_latest_price_subscription_when_risk_owner_missing_downstream() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None, frozenset[str], bool]] = []

        async def list_subscriptions(self):
            return [
                SimpleNamespace(
                    subscription_id="MNQ",
                    symbol="MNQ",
                    timeframe="bar_5m",
                    subscribers=[{"owner_id": "ws:browser"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[{"owner_id": "ws:browser"}],
                    bar_subscribers=[],
                )
            ]

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append(
                (
                    symbol,
                    timeframe,
                    frozenset(kwargs.get("streams") or ()),
                    bool(kwargs.get("force_restart")),
                )
            )
            return SimpleNamespace(
                success=True,
                symbol_state="active",
                subscribers=[{"owner_id": "risk-service"}],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[{"owner_id": "risk-service"}],
                bar_subscribers=[],
                historical_bars=[],
            )

        async def release_subscription(self, *_args, **_kwargs):
            return SimpleNamespace(success=True, error=None)

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "MNQ", "position": -2, "avg_cost": 28707.69}]}
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True
    assert helper.ensure_calls == [
        ("MNQ", None, frozenset({"latest_price"}), True)
    ]


@pytest.mark.asyncio
async def test_refresh_does_not_list_downstream_subscriptions_by_default() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None]] = []

        async def list_subscriptions(self):
            raise AssertionError("list_subscriptions must not run during periodic refresh")

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append((symbol, timeframe))
            return SimpleNamespace(
                success=True,
                symbol_state="active",
                subscribers=[],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[],
                bar_subscribers=[],
                historical_bars=[],
            )

        async def release_subscription(self, *_args, **_kwargs):
            return SimpleNamespace(success=True, error=None)

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "MNQ", "position": -2, "avg_cost": 28707.69}]}
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True
    assert helper.ensure_calls == [("MNQ", None)]


@pytest.mark.asyncio
async def test_refresh_does_not_subscribe_rule_symbol_without_position_for_latest_price() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None, frozenset[str]]] = []

        async def list_subscriptions(self):
            return []

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append((symbol, timeframe, frozenset(kwargs.get("streams") or ())))
            return SimpleNamespace(success=True, enabled_streams=frozenset(kwargs.get("streams") or ()))

        async def release_subscription(self, *_args, **_kwargs):
            return SimpleNamespace(success=True, error=None)

    service = RiskService(RiskServiceSettings(), state_store=RiskStateStore())
    service.engine.upsert_rule(
        RiskRule(
            id="spy:strategy_exit:1",
            symbol="SPY",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"t1","exit_mode":"fixed"}',
        )
    )
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True
    assert helper.ensure_calls == []


@pytest.mark.asyncio
async def test_refresh_releases_stale_downstream_subscriptions_when_market_is_closed() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None]] = []
            self.release_calls: list[tuple[str, str | None]] = []

        async def list_subscriptions(self):
            return [
                SimpleNamespace(
                    symbol="MES",
                    timeframe="bar_1m",
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[],
                    bar_subscribers=[{"owner_id": "risk-service"}],
                )
            ]

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append((symbol, timeframe))
            return SimpleNamespace(success=True)

        async def release_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.release_calls.append((symbol, timeframe))
            return SimpleNamespace(success=True, error=None)

    service = RiskService(RiskServiceSettings())
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    next_open = datetime.now(timezone.utc) + timedelta(hours=1)
    service._market_data_subscription_open = lambda _symbol, _now=None: (False, next_open)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True

    assert helper.ensure_calls == []
    assert helper.release_calls == [("MES", "bar_1m")]

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True
    assert helper.release_calls == [("MES", "bar_1m")]
