from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.risk.models import RiskRule
from src.risk_service.application import _hydrate_positions_from_account
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.server.account import AccountPositionsResponse
from ati_shared_sdk.common.market_data.api import MarketDataServiceResponseError


@pytest.mark.asyncio
async def test_missing_prices_coalesce_global_recovery_without_replacing_position_targets():
    service = RiskService(RiskServiceSettings())
    fresh_price = SimpleNamespace(best_live_price=lambda **_: 100)
    store = SimpleNamespace(get_price=AsyncMock(side_effect=[None, fresh_price, None]))
    service.set_state_store(store)
    service._position_subscription_targets = {("MNQ", None), ("MES", None)}
    started, release = asyncio.Event(), asyncio.Event()

    async def recover(**_):
        started.set()
        await release.wait()
        return False

    service.recover_market_data_subscriptions = AsyncMock(side_effect=recover)
    mnq = SimpleNamespace(symbol="MNQ", local_symbol="MNQZ6", contract_id=42, quantity=1)
    mes = SimpleNamespace(symbol="MES", local_symbol="MESZ6", contract_id=43, quantity=1)
    task = asyncio.create_task(service.recover_missing_live_market_price(mnq, reason="monitor_missing_live_price"))
    await started.wait()
    assert await service.recover_missing_live_market_price(mes, reason="bar_trigger_no_price") is None
    release.set()
    assert await task is fresh_price
    assert await service.recover_missing_live_market_price(mnq, reason="monitor_missing_live_price") is None
    service.recover_market_data_subscriptions.assert_awaited_once()
    assert service._position_subscription_targets == {("MNQ", None), ("MES", None)}


def test_downstream_subscription_owner_matches_canonical_bar_id_for_short_timeframe() -> None:
    """A rule's ``5m`` timeframe must match market-data's ``bar_5m`` ID."""

    service = RiskService(RiskServiceSettings())
    status = SimpleNamespace(
        subscription_id="MNQ|bar_5m",
        symbol="MNQ",
        timeframe="bar_5m",
        bar_subscribers=[{"owner_id": "risk-service"}],
    )

    assert service._downstream_subscription_has_owner(
        [status],
        ("MNQ", "5m"),
        owner_id="risk-service",
        stream="bar",
    )


@pytest.mark.asyncio
async def test_risk_reload_replaces_strategy_spec_runtime_for_notified_symbols() -> None:
    service = RiskService(RiskServiceSettings())
    loaded: list[str] = []

    async def _load(symbol: str) -> bool:
        loaded.append(symbol)
        return symbol == "MNQ"

    service.set_spec_runtime_loader(_load)

    assert await service.reload_spec_runtime_for_symbols(["mnq", "MNQ", "mes"]) == {
        "MNQ": True,
        "MES": False,
    }
    assert loaded == ["MNQ", "MES"]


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
async def test_reconcile_releases_only_flat_symbol_orphan_and_keeps_open_symbol() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[str] = []
            self.release_calls: list[tuple[str, str | None]] = []

        async def list_subscriptions(self):
            return [
                SimpleNamespace(
                    subscription_id=symbol,
                    symbol=symbol,
                    timeframe=None,
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[{"owner_id": "risk-service"}],
                    bar_subscribers=[],
                )
                for symbol in ("MNQ", "MES")
            ]

        async def ensure_subscription(self, _owner_id, symbol, *_args, **_kwargs):
            self.ensure_calls.append(symbol)
            return SimpleNamespace(success=True)

        async def release_subscription(
            self,
            _owner_id: str,
            symbol: str,
            timeframe: str | None,
            *_args,
            **_kwargs,
        ):
            self.release_calls.append((symbol, timeframe))
            return SimpleNamespace(success=True, error=None)

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {"symbol": "MNQ", "position": 0, "avg_cost": 0},
                {"symbol": "MES", "position": 1, "avg_cost": 6500},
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
    assert helper.release_calls == [("MNQ", None)]
    assert helper.ensure_calls == []
    assert set(service._active_rule_subscriptions) == {("MES", None)}


def test_configured_subscription_remains_an_explicit_risk_target() -> None:
    service = RiskService(
        RiskServiceSettings(market_data_rest_instruments=(("MNQ", None),))
    )

    assert service._collect_rule_subscription_targets() == {
        ("MNQ", None): {"configured"}
    }


@pytest.mark.asyncio
async def test_refresh_skips_disabled_symbol_position_latest_price() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None, frozenset[str]]] = []

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.ensure_calls.append((symbol, timeframe, frozenset(kwargs.get("streams") or ())))
            return SimpleNamespace(success=True, enabled_streams=frozenset(kwargs.get("streams") or ()))

        async def release_subscription(self, *_args, **_kwargs):
            return SimpleNamespace(success=True, error=None)

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "IBKR", "position": 2.133, "avg_cost": 34.058556}]}
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.ensure_calls == []


@pytest.mark.asyncio
async def test_refresh_keeps_latest_price_subscription_for_multiple_contract_month_positions() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str | None, frozenset[str], bool]] = []
            self.owner_restored = False

        async def list_subscriptions(self):
            if not self.owner_restored:
                return []
            return [
                SimpleNamespace(
                    symbol="MNQ",
                    timeframe=None,
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[{"owner_id": "risk-service"}],
                    bar_subscribers=[],
                )
            ]

        async def ensure_subscription(self, _owner_id: str, symbol: str, timeframe: str | None, *args, **kwargs):
            self.owner_restored = True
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


@pytest.mark.asyncio
async def test_account_position_bootstrap_hydrates_state_and_triggers_latest_price_refresh() -> None:
    class _AccountClient:
        async def fetch_positions(self, *, refresh: bool = False) -> AccountPositionsResponse:
            assert refresh is True
            return AccountPositionsResponse.model_validate(
                {
                    "account": "DU123",
                    "currency": "USD",
                    "updated_at": "2026-06-15T12:00:00+00:00",
                    "count": 1,
                    "positions": [
                        {
                            "account": "DU123",
                            "symbol": "MNQ",
                            "sec_type": "FUT",
                            "position": 1,
                            "avg_cost": 24400.0,
                            "local_symbol": "MNQM6",
                            "contract_id": 3003,
                            "mark_price": 24420.25,
                        }
                    ],
                }
            )

    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(RiskServiceSettings(), state_store=store)
    refresh_targets: list[tuple[str, int | None, str | None]] = []

    def _capture_refresh(positions):
        for position in positions:
            refresh_targets.append(
                (position.symbol, position.contract_id, position.local_symbol)
            )

    service.request_market_data_refresh_for_positions = _capture_refresh  # type: ignore[method-assign]

    count = await _hydrate_positions_from_account(
        account_client=_AccountClient(),  # type: ignore[arg-type]
        state_store=store,
        risk_service=service,
    )

    assert count == 1
    assert refresh_targets == [("MNQ", 3003, "MNQM6")]
    cached = await store.list_positions()
    assert len(cached) == 1
    assert cached[0].contract_id == 3003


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
            self.owner_restored = False

        async def list_subscriptions(self):
            if self.owner_restored:
                return [
                    SimpleNamespace(
                        subscription_id="MNQ",
                        symbol="MNQ",
                        timeframe=None,
                        subscribers=[{"owner_id": "risk-service"}],
                        dom_subscribers=[],
                        ticker_subscribers=[],
                        latest_price_subscribers=[{"owner_id": "risk-service"}],
                        bar_subscribers=[],
                    )
                ]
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
            self.owner_restored = True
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
async def test_subscription_failure_waits_for_another_actual_source() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls = 0

        async def list_subscriptions(self):
            return []

        async def ensure_subscription(self, *_args, **_kwargs):
            self.ensure_calls += 1
            return SimpleNamespace(
                success=True,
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
        {"positions": [{"symbol": "MNQ", "position": 1, "avg_cost": 24400.0}]}
    )
    service = RiskService(
        RiskServiceSettings(market_data_retry_interval_seconds=0.0), state_store=store
    )
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.recover_market_data_subscriptions(reason="test") is False
    assert helper.ensure_calls == 1
    events = await service.list_recent_events()
    assert len(events) == 1
    assert events[0].rule_id == "system:market-data-subscription"
    assert events[0].level.value == "critical"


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

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.ensure_calls == [("MNQ", None)]


def test_crypto_subscription_market_is_open_on_weekends() -> None:
    sunday = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    service = RiskService(RiskServiceSettings())

    assert service._market_data_subscription_open("BTC/USDT", sunday) == (
        True,
        None,
    )
    assert service._market_data_subscription_open(
        "BTC/USDT:USDT",
        sunday,
    ) == (True, None)


@pytest.mark.asyncio
async def test_healthy_downstream_reconciliation_uses_one_registry_read() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.list_calls = 0
            self.ensure_calls = 0

        async def list_subscriptions(self):
            self.list_calls += 1
            return [
                SimpleNamespace(
                    subscription_id="MNQ",
                    symbol="MNQ",
                    timeframe=None,
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[{"owner_id": "risk-service"}],
                    bar_subscribers=[],
                )
            ]

        async def ensure_subscription(
            self,
            _owner_id: str,
            _symbol: str,
            _timeframe: str | None,
            *_args,
            **_kwargs,
        ):
            self.ensure_calls += 1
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
        {"positions": [{"symbol": "MNQ", "position": 1, "avg_cost": 24400.0}]}
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.ensure_calls == 1

    assert await service.refresh_market_data_subscriptions(
        reconcile_downstream=True
    ) is True
    assert helper.list_calls == 1
    assert helper.ensure_calls == 1

    health = service.service_health_metrics()
    assert health["active_subscriptions"] == 1
    assert health["position_subscription_targets"] == 0
    assert health["unsupported_subscriptions"] == 0


@pytest.mark.asyncio
async def test_capability_rejection_is_not_retried_until_risk_service_restarts() -> None:
    class _MarketDataHelper:
        def __init__(self) -> None:
            self.ensure_calls = 0

        async def ensure_subscription(self, *_args, **_kwargs):
            self.ensure_calls += 1
            raise MarketDataServiceResponseError(
                409,
                "Alpaca Paper adapter does not support asset_class",
            )

        async def release_subscription(self, *_args, **_kwargs):
            return SimpleNamespace(success=True, error=None)

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "MNQ", "position": 1, "avg_cost": 24400.0}]}
    )
    service = RiskService(RiskServiceSettings(), state_store=store)
    helper = _MarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]

    assert await service.refresh_market_data_subscriptions() is True
    assert await service.refresh_market_data_subscriptions() is True
    assert helper.ensure_calls == 1
    assert service._unsupported_rule_subscriptions == {
        ("MNQ", None): "Alpaca Paper adapter does not support asset_class"
    }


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
