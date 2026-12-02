from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderType
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission
from src.risk_service.config import RiskServiceSettings
from src.risk_service.global_state import GlobalRiskCache, GlobalRiskRuntime, GlobalRiskSettings


class _FakeRedisClient:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.expire_calls: list[tuple[str, int]] = []

    async def set(self, key: str, value: Any, *, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def mset(self, values) -> None:
        self.store.update(values)

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.store.pop(key, None)

    async def expire(self, key: str, seconds: int) -> None:
        self.expire_calls.append((key, int(seconds)))


class _FakeRedisManager:
    def __init__(self, client: _FakeRedisClient) -> None:
        self.client = client

    async def get_client(self) -> _FakeRedisClient:
        return self.client


@pytest.mark.asyncio
async def test_global_halt_cache_applies_ttl_for_until_and_daily_halt() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))
    scope = await cache.bind_scope(adapter_id="ibkr_paper", account="paper-account-a")

    until = datetime.now(timezone.utc) + timedelta(minutes=7)
    await cache.set_halt_until(until.isoformat())
    await cache.set_daily_halt_with_ttl(True, until=until)

    expire_by_key = dict(client.expire_calls)
    until_key = f"risk:global:halt:until:{scope}"
    daily_key = f"risk:global:halt:daily_active:{scope}"
    assert until_key in expire_by_key
    assert daily_key in expire_by_key
    assert 1 <= expire_by_key[until_key] <= 420
    assert 1 <= expire_by_key[daily_key] <= 420


@pytest.mark.asyncio
async def test_order_service_risk_gate_handles_redis_bytes_payload() -> None:
    client = _FakeRedisClient()
    scope = "ibkr_paper:account-a"
    client.store["risk:global:adapter_scope:ibkr_paper"] = scope
    client.store[f"risk:global:halt:daily_active:{scope}"] = b"1"
    service = OrderExecutionService(
        repository=SimpleNamespace(),
        settings=OrdersServiceSettings(),
        redis_manager=_FakeRedisManager(client),
    )
    service._broker_manifest_cache = {  # noqa: SLF001
        "adapter_id": "ibkr_paper",
        "environment": "PAPER",
    }

    with pytest.raises(OrderExecutionError):
        await service._enforce_global_risk_gate(None)


@pytest.mark.asyncio
async def test_order_service_risk_gate_allows_close_position_submission_when_halted() -> None:
    client = _FakeRedisClient()
    client.store["risk:global:halt:daily_active"] = "1"
    service = OrderExecutionService(
        repository=SimpleNamespace(),
        settings=OrdersServiceSettings(),
        redis_manager=_FakeRedisManager(client),
    )
    submission = OrderSubmission(
        symbol="MES",
        side=OrderSide.SELL,
        quantity=1.0,
        order_type=OrderType.MARKET,
        raw_payload={"close_position": True},
    )

    await service._enforce_global_risk_gate(submission)


@pytest.mark.asyncio
async def test_runner_reads_halt_only_for_its_selected_connection():
    from src.broker_runner.trading_gate import check_trading_gate
    from ati_shared_sdk.common.broker.errors import BrokerError
    client=_FakeRedisClient()
    client.store.update({'risk:global:adapter_scope:ibkr_paper':'ib-scope',
        'risk:global:adapter_scope:alpaca_paper':'alpaca-scope',
        'risk:global:halt:daily_active:ib-scope':'1'})
    await check_trading_gate(_FakeRedisManager(client),None,profile_id='',adapter_id='alpaca_paper')
    with pytest.raises(BrokerError,match='loss protection'):
        await check_trading_gate(_FakeRedisManager(client),None,profile_id='',adapter_id='ibkr_paper')


@pytest.mark.asyncio
async def test_runner_retains_configured_risk_gate_when_evidence_is_unavailable():
    from src.broker_runner.trading_gate import check_trading_gate
    from ati_shared_sdk.common.broker.errors import BrokerError
    with pytest.raises(BrokerError,match='protection state is unavailable'):
        await check_trading_gate(_FakeRedisManager(_FakeRedisClient()),None,profile_id='',adapter_id='alpaca_paper')


@pytest.mark.asyncio
async def test_option_gate_requires_an_explicit_halt_for_the_execution_scope():
    from src.broker_runner.trading_gate import check_trading_gate
    from ati_shared_sdk.common.broker.errors import BrokerError
    client = _FakeRedisClient()
    manager = _FakeRedisManager(client)
    args = dict(profile_id='', adapter_id='alpaca_paper', allow_unconfigured=True)
    client.store['risk:global:halt:daily_active:other-scope'] = '1'

    assert (await check_trading_gate(manager, None, **args))['permitted']

    client.store['risk:global:adapter_scope:alpaca_paper'] = 'option-scope'
    assert (await check_trading_gate(manager, None, **args))['permitted']

    client.store['risk:global:halt:daily_active:option-scope'] = '1'
    with pytest.raises(BrokerError) as halted:
        await check_trading_gate(manager, None, **args)
    assert halted.value.code == 'risk_global_halt'


@pytest.mark.asyncio
async def test_account_equity_baselines_are_isolated_by_adapter_and_account() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    runtime._cache = cache  # type: ignore[assignment]

    await runtime._update_drawdown_from_account_snapshot(
        {
            "account": "ib-account",
            "fields": {"BrokerAdapterId": {"value": "ibkr_paper"}},
            "metrics": {"NetLiquidation": 1_000_000.0, "DailyPnL": -1.0},
        }
    )
    ib_scope = str(client.store["risk:global:adapter_scope:ibkr_paper"])

    await runtime._update_drawdown_from_account_snapshot(
        {
            "account": "alpaca-account",
            "fields": {"BrokerAdapterId": {"value": "alpaca_paper"}},
            "metrics": {"NetLiquidation": 10_000.0, "DailyPnL": -1.0},
        }
    )
    alpaca_scope = str(client.store["risk:global:adapter_scope:alpaca_paper"])

    assert ib_scope != alpaca_scope
    assert client.store[f"risk:global:today:peak_equity:{ib_scope}"] == "1000000.0"
    assert client.store[f"risk:global:today:peak_equity:{alpaca_scope}"] == "10000.0"
    assert client.store[f"risk:global:today:drawdown_ratio:{ib_scope}"] == "0.0"
    assert client.store[f"risk:global:today:drawdown_ratio:{alpaca_scope}"] == "0.0"
    assert f"risk:global:halt:daily_active:{alpaca_scope}" not in client.store


@pytest.mark.asyncio
async def test_account_risk_settings_are_isolated_by_account_not_adapter() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))
    ib_settings = GlobalRiskSettings(0.04, 2, 2, 1, daily_max_loss=500.0)
    alpaca_settings = GlobalRiskSettings(0.10, 5, 4, 2, daily_max_loss=2_000.0)

    await cache.save_settings(ib_settings, "ibkr_paper", broker_account_id="ib-account")
    await cache.save_settings(alpaca_settings, "alpaca_paper", broker_account_id="alpaca-account")

    assert await cache.load_settings("ibkr_paper", broker_account_id="ib-account") == ib_settings
    assert await cache.load_settings("alpaca_paper", broker_account_id="alpaca-account") == alpaca_settings
    assert "risk:account:settings:ibkr_paper" not in client.store
    assert "risk:account:settings:alpaca_paper" not in client.store


@pytest.mark.asyncio
async def test_global_risk_settings_are_isolated_by_broker_account_uuid() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))
    first = GlobalRiskSettings(0.03, 2, 1, 1, daily_max_loss=250.0)
    second = GlobalRiskSettings(0.12, 6, 4, 3, daily_max_loss=3_000.0)

    await cache.save_settings(first, "sim", broker_account_id="account-uuid-a")
    await cache.save_settings(second, "sim", broker_account_id="account-uuid-b")

    assert await cache.load_settings("sim", broker_account_id="account-uuid-a") == first
    assert await cache.load_settings("sim", broker_account_id="account-uuid-b") == second
    assert client.store["risk:broker_account:settings:account-uuid-a"] != client.store[
        "risk:broker_account:settings:account-uuid-b"
    ]


@pytest.mark.asyncio
async def test_runtime_state_is_isolated_for_two_accounts_on_same_adapter() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))
    first_scope = await cache.bind_scope(
        adapter_id="sim", account="SIM-001", broker_account_id="account-uuid-a",
    )
    await cache.set_day_peak_equity(100_000.0)
    second_scope = await cache.bind_scope(
        adapter_id="sim", account="SIM-001", broker_account_id="account-uuid-b",
    )
    await cache.set_day_peak_equity(25_000.0)

    await cache.bind_broker_account("account-uuid-a")
    assert await cache.get_day_peak_equity() == 100_000.0
    assert first_scope != second_scope


@pytest.mark.asyncio
async def test_reading_an_adapter_scope_does_not_change_the_runtime_active_scope() -> None:
    client = _FakeRedisClient()
    runtime_cache = GlobalRiskCache(_FakeRedisManager(client))
    ib_scope = await runtime_cache.bind_scope(adapter_id="ibkr_paper", account="ib-account")
    await runtime_cache.bind_scope(adapter_id="alpaca_paper", account="alpaca-account")
    client.store["risk:global:active_scope"] = ib_scope

    request_cache = GlobalRiskCache(_FakeRedisManager(client))
    assert await request_cache.bind_adapter("alpaca_paper") == client.store[
        "risk:global:adapter_scope:alpaca_paper"
    ]
    assert client.store["risk:global:active_scope"] == ib_scope


@pytest.mark.asyncio
async def test_daily_equity_ledger_records_account_funds_change_without_resetting_peak() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))
    scope = await cache.bind_scope(adapter_id="ibkr_paper", account="paper-account-a")
    observed_at = datetime(2026, 8, 25, 13, 30, tzinfo=timezone.utc)

    await cache.record_daily_equity(
        date_key="2026-08-25",
        equity=100_000.0,
        observed_at=observed_at,
        broker_daily_pnl=0.0,
    )
    ledger = await cache.record_daily_equity(
        date_key="2026-08-25",
        equity=98_750.0,
        observed_at=observed_at + timedelta(minutes=5),
        broker_daily_pnl=250.0,
    )

    assert ledger["scope"] == scope
    assert ledger["opening_equity"] == 100_000.0
    assert ledger["peak_equity"] == 100_000.0
    assert ledger["latest_equity"] == 98_750.0
    assert ledger["equity_change"] == -1_250.0
    assert ledger["broker_daily_pnl"] == 250.0
    assert ledger["sample_count"] == 2
    assert await cache.get_day_equity_change() == -1_250.0


@pytest.mark.asyncio
async def test_clear_adapter_account_state_clears_only_target_adapter_baseline() -> None:
    client = _FakeRedisClient()
    cache = GlobalRiskCache(_FakeRedisManager(client))

    ib_scope = await cache.bind_scope(adapter_id="ibkr_paper", account="ib-account")
    await cache.set_day_peak_equity(1_000_000.0)
    alpaca_scope = await cache.bind_scope(
        adapter_id="alpaca_paper", account="alpaca-account"
    )
    await cache.set_day_peak_equity(10_000.0)
    cleared = await cache.clear_adapter_account_state("ibkr_paper")
    rebound_ib_scope = await cache.bind_scope(
        adapter_id="ibkr_paper", account="ib-account"
    )

    assert cleared is True
    assert rebound_ib_scope == ib_scope
    assert rebound_ib_scope != alpaca_scope
    assert await cache.get_day_peak_equity() is None
    assert client.store[f"risk:global:today:peak_equity:{alpaca_scope}"] == "10000.0"


class _SpyCache:
    async def load_halt_release(self):
        return {}

    async def halt_state_hash(self):
        return 'synthetic-state-hash'

    halt_release_window = staticmethod(GlobalRiskCache.halt_release_window)
    halt_release_status = GlobalRiskCache.halt_release_status

    def __init__(self) -> None:
        self.daily_halt_calls: list[tuple[bool, datetime | None]] = []
        self.cleared_initial_equity = False
        self.cleared_halt_snapshot = False
        self.halt_until: str | None = None
        self.halt_snapshot: dict[str, Any] | None = None
        self.initial_equity: float | None = None
        self.peak_equity: float | None = None
        self.drawdown_ratio = 0.2
        self.loss_streak_trades = 0
        self.loss_streak_days = 0
        self.evaluate_calls = 0
        self.scope: tuple[str, str] | None = None
        self.cleared_halt_notifications = False
        self.cleared_adapter_ids: list[str] = []
        self.equity_change: float | None = None
        self.broker_daily_pnl: float | None = None
        self.realized_daily_pnl: float | None = None
        self.daily_equity: dict[str, Any] | None = None
        self.day_date: str | None = None
        self.loss_streak_last_evaluated_day: str | None = None

    async def bind_scope(
        self, *, adapter_id: str, account: str, broker_account_id: str | None = None
    ) -> str:
        self.scope = (adapter_id, account)
        return f"{adapter_id}:test"

    async def bind_adapter(self, adapter_id: str) -> str:
        self.scope = (adapter_id, self.scope[1] if self.scope else "test-account")
        return f"{adapter_id}:test"

    async def active_scope(self) -> str | None:
        return f"{self.scope[0]}:test" if self.scope else "ibkr_paper:test"

    async def bind_active_scope(self) -> str | None:
        return await self.active_scope()

    async def scope_identity(self):
        return {"schemaVersion": "account-risk-identity.v2", "adapter_id": "ibkr_paper",
                "broker_account_id": "test-logical", "account_fingerprint": "a" * 64}

    async def identity_diagnostics(self):
        return {"verified": True, "equityBaselineReady": True,
                "legacyIdentityUnverified": False, "tradeLossStreakEvidence": "VERIFIED"}

    async def set_trade_evidence_verified(self, value: bool):
        assert value is True

    async def is_stored_daily_halt(self) -> bool:
        return False

    async def load_settings(self, adapter_id: str | None = None, *, broker_account_id=None):
        return SimpleNamespace(
            max_drawdown_ratio=0.05,
            max_loss_streak_trades=3,
            consecutive_loss_days_threshold=2,
            daily_max_loss=None,
            single_trade_max_loss=None,
            halt_duration_days=1,
            weekend_force_close=False,
        )

    async def get_drawdown_ratio(self) -> float:
        return self.drawdown_ratio

    async def get_loss_streak_trades(self) -> int:
        return self.loss_streak_trades

    async def get_loss_streak_days(self) -> int:
        return self.loss_streak_days

    async def is_daily_halt(self) -> bool:
        return False

    async def get_halt_until(self) -> str | None:
        return self.halt_until

    async def save_halt_snapshot(
        self,
        payload: dict[str, Any],
        *,
        until: datetime | None = None,
        until_iso: str | None = None,
    ) -> None:
        self.halt_snapshot = dict(payload)

    async def load_halt_snapshot(self) -> dict[str, Any] | None:
        return self.halt_snapshot

    async def clear_halt_snapshot(self) -> None:
        self.cleared_halt_snapshot = True
        self.halt_snapshot = None

    async def set_daily_halt(self, active: bool) -> None:
        self.daily_halt_calls.append((active, None))

    async def set_daily_halt_with_ttl(
        self, active: bool, *, until: datetime | None
    ) -> None:
        self.daily_halt_calls.append((active, until))

    async def set_loss_streak_trades(self, count: int, *, sequence=None) -> None:
        self.loss_streak_trades = count

    async def set_loss_streak_days(self, count: int) -> None:
        self.loss_streak_days = count

    async def get_loss_streak_last_evaluated_day(self) -> str | None:
        return self.loss_streak_last_evaluated_day

    async def set_loss_streak_last_evaluated_day(self, date_key: str) -> None:
        self.loss_streak_last_evaluated_day = date_key

    async def set_halt_until(self, until: str | None) -> None:
        self.halt_until = until

    async def clear_halt_notifications(self) -> None:
        self.cleared_halt_notifications = True

    async def clear_adapter_account_state(self, adapter_id: str) -> bool:
        self.cleared_adapter_ids.append(adapter_id)
        return True

    async def set_drawdown_ratio(self, ratio: float) -> None:
        self.drawdown_ratio = ratio

    async def get_day_initial_equity(self) -> float | None:
        return self.initial_equity

    async def set_day_initial_equity(self, value: float) -> None:
        self.initial_equity = value

    async def get_day_peak_equity(self) -> float | None:
        return self.peak_equity

    async def set_day_peak_equity(self, value: float) -> None:
        self.peak_equity = value

    async def get_day_date(self) -> str | None:
        return self.day_date

    async def set_day_date(self, date_key: str) -> None:
        self.day_date = date_key

    async def record_daily_equity(
        self,
        *,
        date_key: str,
        equity: float,
        observed_at: datetime,
        broker_daily_pnl: float | None,
        broker_pnl_observed_at: datetime | None = None,
        realized_daily_pnl: float | None = None,
        realized_pnl_observed_at: datetime | None = None,
    ) -> dict[str, Any]:
        opening = self.initial_equity if self.initial_equity is not None else equity
        peak = max(self.peak_equity if self.peak_equity is not None else equity, equity)
        self.equity_change = equity - opening
        self.broker_daily_pnl = broker_daily_pnl
        self.realized_daily_pnl = realized_daily_pnl
        self.daily_equity = {
            "date": date_key,
            "opening_equity": opening,
            "peak_equity": peak,
            "low_equity": min(opening, equity),
            "latest_equity": equity,
            "equity_change": self.equity_change,
            "broker_daily_pnl": broker_daily_pnl,
            "realized_daily_pnl": realized_daily_pnl,
            "sample_count": 1,
            "last_observed_at": observed_at.isoformat(),
        }
        return self.daily_equity

    async def get_day_equity_change(self) -> float | None:
        return self.equity_change

    async def get_day_realized_pnl(self) -> float | None:
        return self.realized_daily_pnl

    async def load_daily_equity_ledger(self, date_key: str | None = None) -> dict[str, Any] | None:
        return self.daily_equity

    async def clear_day_equity_metrics(self) -> None:
        self.equity_change = None
        self.broker_daily_pnl = None
        self.realized_daily_pnl = None

    async def clear_day_initial_equity(self) -> None:
        self.cleared_initial_equity = True
        self.initial_equity = None

    async def clear_day_peak_equity(self) -> None:
        self.peak_equity = None


class _NotificationPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.messages.append((channel, payload))


class _NotificationCache:
    async def get_halt_notification(self, _scope: str) -> str | None:
        return None

    async def set_halt_notification(
        self, _scope: str, _token: str, *, until: datetime | None
    ) -> None:
        return None


@pytest.mark.asyncio
async def test_halt_status_push_reads_the_explicit_reset_account() -> None:
    publisher = _NotificationPublisher()
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(), redis_manager=SimpleNamespace(),
        pubsub=publisher, orders_client=None,
    )
    account = "88d5ee41-e5ad-419e-9ff6-a8abbaca229a"
    runtime.describe_halt_status = AsyncMock(return_value={
        "daily_halt": False, "halt_until": None,
        "timestamp": "2026-11-18T16:00:00Z",
    })
    await runtime.publish_halt_status(account)
    runtime.describe_halt_status.assert_awaited_once_with(
        broker_account_id=account, _preserve_bound_scope=True,
    )
    topic, payload = publisher.messages[0]
    assert topic == f"risk.global_halt.{account}"
    assert payload["broker_account_id"] == account
    assert payload["daily_halt"] is False


@pytest.mark.asyncio
async def test_account_snapshot_without_adapter_identity_does_not_bind_or_compare() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.initial_equity = 1_000_000.0
    spy_cache.peak_equity = 1_000_000.0
    runtime._cache = spy_cache  # type: ignore[assignment]

    await runtime._update_drawdown_from_account_snapshot(
        {
            "account": "alpaca-account",
            "metrics": {"NetLiquidation": 10_000.0, "DailyPnL": 0.0},
        }
    )

    assert spy_cache.scope is None
    assert spy_cache.initial_equity == 1_000_000.0
    assert spy_cache.peak_equity == 1_000_000.0
    assert spy_cache.evaluate_calls == 0


@pytest.mark.asyncio
async def test_evaluate_daily_halt_sets_ttl_boundary_when_halted() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    runtime._cache = spy_cache  # type: ignore[assignment]

    published = {"count": 0, "until_iso": None}

    async def _fake_publish(scope: str, until_iso: str | None = None) -> None:
        published["count"] += 1
        published["until_iso"] = until_iso

    runtime._publish_global_halt_notification = _fake_publish  # type: ignore[method-assign]

    await runtime._evaluate_daily_halt()

    assert published["count"] == 1
    assert spy_cache.daily_halt_calls
    active, until = spy_cache.daily_halt_calls[-1]
    assert active is True
    assert isinstance(until, datetime)
    assert until.tzinfo is not None
    assert until > datetime.now(timezone.utc)
    assert isinstance(published["until_iso"], str)


@pytest.mark.asyncio
async def test_global_halt_publishes_durable_notification_with_localized_content() -> None:
    publisher = _NotificationPublisher()
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=publisher,  # type: ignore[arg-type]
        orders_client=None,
    )
    runtime._cache = _NotificationCache()  # type: ignore[assignment]

    async def _payload(_scope: str, _until_iso: str | None):
        return (
            "账户风控停交易已触发",
            {
                "event": "GLOBAL_TRADING_HALTED",
                "scope": "daily",
                "trigger_loss_streak_days": 1,
                "loss_streak_days": 2,
                "consecutive_loss_days_threshold": 2,
            },
        )

    runtime._build_halt_notification_payload = _payload  # type: ignore[method-assign]

    await runtime._publish_global_halt_notification("daily", "2026-09-14T04:00:00+00:00")

    assert [channel for channel, _payload in publisher.messages] == [
        "risk.alert",
        "notifications",
    ]
    notification = publisher.messages[1][1]
    assert notification["category"] == "risk"
    assert notification["metadata"]["event"] == "GLOBAL_TRADING_HALTED"
    assert "Consecutive losing days" in notification["metadata"]["localized_content"]["en"]["message"]


@pytest.mark.asyncio
async def test_loss_streak_query_is_filtered_to_the_bound_adapter() -> None:
    captured: dict[str, Any] = {}

    class _OrdersClient:
        async def list_orders(self, params: dict[str, Any]) -> Any:
            captured.update(params)
            return SimpleNamespace(items=[SimpleNamespace(status='Filled', realized_pnl=-25.0), SimpleNamespace(status='Filled', realized_pnl=10.0)],
                account_scope={"schemaVersion": "account-order-history.v1", "adapter_id": "ibkr_paper",
                               "broker_account_id": "test-logical", "account_fingerprint": "a" * 64})

    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=_OrdersClient(),
    )
    spy_cache = _SpyCache()
    spy_cache.scope = ("ibkr_paper", "paper-account-a")
    runtime._cache = spy_cache  # type: ignore[assignment]
    runtime._account_identity = ('ibkr_paper', 'paper-account-a')

    async def _skip_halt_evaluation() -> None:
        return None

    runtime._evaluate_daily_halt = _skip_halt_evaluation  # type: ignore[method-assign]
    await runtime._evaluate_loss_streak_trades()

    assert captured["adapter_id"] == "ibkr_paper"
    assert captured["broker_account_id"] == "test-logical"
    assert captured["account_fingerprint"] == "a" * 64
    assert "status" not in captured
    assert spy_cache.loss_streak_trades == 1


@pytest.mark.asyncio
async def test_day_boundary_watcher_bootstrap_does_not_clear_existing_halt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    runtime._cache = spy_cache  # type: ignore[assignment]

    reset_calls = {"count": 0}

    async def _fake_reset_daily_halt() -> None:
        reset_calls["count"] += 1

    runtime._reset_daily_halt = _fake_reset_daily_halt  # type: ignore[method-assign]

    sleep_calls = {"count": 0}

    async def _fake_sleep(_: float) -> None:
        sleep_calls["count"] += 1
        raise asyncio.CancelledError()

    monkeypatch.setattr("src.risk_service.global_state.asyncio.sleep", _fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await runtime._day_boundary_watcher()

    assert sleep_calls["count"] == 1
    assert reset_calls["count"] == 0


@pytest.mark.asyncio
async def test_reset_daily_halt_clears_initial_equity() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    runtime._cache = spy_cache  # type: ignore[assignment]

    await runtime._reset_daily_halt()

    assert spy_cache.daily_halt_calls[-1] == (False, None)
    assert spy_cache.cleared_initial_equity is True
    assert spy_cache.cleared_halt_snapshot is True
    assert spy_cache.peak_equity is None


@pytest.mark.asyncio
async def test_adapter_switch_preserves_account_risk_history() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.halt_until = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    spy_cache.halt_snapshot = {"scope": "global"}
    spy_cache.initial_equity = 125_000.0
    spy_cache.peak_equity = 130_000.0
    spy_cache.drawdown_ratio = 0.08
    spy_cache.loss_streak_trades = 3
    spy_cache.loss_streak_days = 2
    runtime._cache = spy_cache  # type: ignore[assignment]
    runtime._latest_positions = {"old-position": {"symbol": "MNQ", "position": 1}}

    await runtime.reset_account_risk_state(target_adapter_id="alpaca_paper")

    assert spy_cache.halt_until is not None
    assert spy_cache.halt_snapshot == {"scope": "global"}
    assert spy_cache.loss_streak_trades == 3
    assert spy_cache.loss_streak_days == 2
    assert spy_cache.drawdown_ratio == 0.08
    assert spy_cache.initial_equity == 125_000.0
    assert spy_cache.peak_equity == 130_000.0
    assert spy_cache.cleared_adapter_ids == []
    assert runtime._latest_positions == {}


@pytest.mark.asyncio
async def test_account_snapshot_positive_broker_pnl_does_not_move_equity_baseline() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.initial_equity = 125_880.0
    spy_cache.peak_equity = 125_880.0
    spy_cache.drawdown_ratio = 0.1891
    runtime._cache = spy_cache  # type: ignore[assignment]

    async def _fake_evaluate() -> None:
        spy_cache.evaluate_calls += 1

    runtime._evaluate_daily_halt = _fake_evaluate  # type: ignore[method-assign]

    await runtime._update_drawdown_from_account_snapshot(
        {
            "account": "paper-account-a",
            "fields": {"BrokerAdapterId": {"value": "ibkr_paper"}},
            "metrics": {
                "NetLiquidation": 102_075.97,
                "RealizedPnL": 0.0,
                "UnrealizedPnL": 857.02,
            }
        }
    )

    assert spy_cache.drawdown_ratio == pytest.approx((125_880.0 - 102_075.97) / 125_880.0)
    assert spy_cache.initial_equity == 125_880.0
    assert spy_cache.peak_equity == 125_880.0
    assert spy_cache.equity_change == pytest.approx(102_075.97 - 125_880.0)
    assert spy_cache.broker_daily_pnl is None
    assert spy_cache.evaluate_calls == 1
    assert spy_cache.scope == ("ibkr_paper", "paper-account-a")


@pytest.mark.asyncio
async def test_loss_streak_day_is_counted_once_when_both_boundary_paths_run() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.day_date = "2026-09-23"
    spy_cache.realized_daily_pnl = -25.0
    runtime._cache = spy_cache  # type: ignore[assignment]

    await runtime._evaluate_loss_streak_days("2026-09-23")
    await runtime._evaluate_loss_streak_days("2026-09-23")

    assert spy_cache.loss_streak_days == 1
    assert spy_cache.loss_streak_last_evaluated_day == "2026-09-23"
    assert spy_cache.halt_until is None


@pytest.mark.asyncio
async def test_account_snapshot_drawdown_tracks_intraday_peak() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.initial_equity = 100_000.0
    spy_cache.peak_equity = 105_000.0
    spy_cache.drawdown_ratio = 0.0
    runtime._cache = spy_cache  # type: ignore[assignment]

    async def _fake_evaluate() -> None:
        spy_cache.evaluate_calls += 1

    runtime._evaluate_daily_halt = _fake_evaluate  # type: ignore[method-assign]

    await runtime._update_drawdown_from_account_snapshot(
        {
            "account": "paper-account-a",
            "fields": {"BrokerAdapterId": {"value": "ibkr_paper"}},
            "metrics": {
                "NetLiquidation": 99_750.0,
                "DailyPnL": -250.0,
            }
        }
    )

    assert spy_cache.drawdown_ratio == pytest.approx(0.05)
    assert spy_cache.peak_equity == 105_000.0
    assert spy_cache.evaluate_calls == 1


@pytest.mark.asyncio
async def test_reset_daily_halt_preserves_global_snapshot_while_halt_window_active() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.halt_until = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    spy_cache.halt_snapshot = {
        "scope": "global",
        "halt_until": spy_cache.halt_until,
        "halt_reason_summary": "周末强制平仓后暂停交易",
        "active_reasons": ["周末强制平仓后暂停交易"],
    }
    runtime._cache = spy_cache  # type: ignore[assignment]

    await runtime._reset_daily_halt()

    assert spy_cache.daily_halt_calls[-1] == (False, None)
    assert spy_cache.cleared_initial_equity is True
    assert spy_cache.cleared_halt_snapshot is False
    assert spy_cache.halt_snapshot is not None
    assert spy_cache.halt_snapshot["halt_reason_summary"] == "周末强制平仓后暂停交易"


@pytest.mark.asyncio
async def test_describe_halt_status_includes_remaining_duration_and_reason_summary() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.halt_until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    runtime._cache = spy_cache  # type: ignore[assignment]
    runtime._calculate_daily_pnl = lambda: asyncio.sleep(0, result=-1500.0)  # type: ignore[method-assign]

    payload = await runtime.describe_halt_status()

    assert payload["halt_active"] is True
    assert payload["remaining_seconds"] is not None
    assert payload["remaining_seconds"] > 0
    assert payload["remaining_duration"]
    assert payload["active_reasons"] == ["回撤率 20.00% ≥ 阈值 5.00%"]
    assert payload["halt_reason_summary"] == "回撤率 20.00% ≥ 阈值 5.00%"


@pytest.mark.asyncio
async def test_describe_halt_status_falls_back_to_trigger_snapshot_when_window_still_active() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    spy_cache.halt_until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    spy_cache.drawdown_ratio = 0.0
    spy_cache.loss_streak_trades = 0
    spy_cache.loss_streak_days = 0
    spy_cache.halt_snapshot = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "scope": "global",
        "halt_until": spy_cache.halt_until,
        "halt_reason_summary": "连续亏损天数 2.00 ≥ 阈值 2.00",
        "active_reasons": ["连续亏损天数 2.00 ≥ 阈值 2.00"],
        "thresholds": {
            "max_drawdown_ratio": 0.05,
            "max_loss_streak_trades": 3,
            "consecutive_loss_days_threshold": 2,
            "daily_max_loss": None,
            "single_trade_max_loss": None,
        },
        "metrics": {
            "drawdown_ratio": 0.0,
            "daily_pnl": -1200.0,
            "loss_streak_trades": 0,
            "loss_streak_days": 2,
        },
        "triggers": {
            "drawdown": False,
            "loss_streak_trades": False,
            "daily_max_loss": False,
            "loss_streak_days": True,
        },
    }
    runtime._cache = spy_cache  # type: ignore[assignment]
    runtime._calculate_daily_pnl = lambda: asyncio.sleep(0, result=0.0)  # type: ignore[method-assign]

    payload = await runtime.describe_halt_status()

    assert payload["halt_active"] is True
    assert payload["active_reasons"] == ["连续亏损天数 2.00 ≥ 阈值 2.00"]
    assert payload["halt_reason_summary"] == "连续亏损天数 2.00 ≥ 阈值 2.00"
    assert payload["trigger_snapshot"]["metrics"]["loss_streak_days"] == 2
    assert payload["triggers"]["loss_streak_days"] is False


@pytest.mark.asyncio
async def test_persist_halt_snapshot_records_current_trigger_metrics() -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )
    spy_cache = _SpyCache()
    runtime._cache = spy_cache  # type: ignore[assignment]
    runtime._calculate_daily_pnl = lambda: asyncio.sleep(0, result=-1500.0)  # type: ignore[method-assign]

    until = datetime.now(timezone.utc) + timedelta(hours=2)
    await runtime._persist_halt_snapshot(scope="daily", until=until, until_iso=until.isoformat())

    assert spy_cache.halt_snapshot is not None
    assert spy_cache.halt_snapshot["scope"] == "daily"
    assert spy_cache.halt_snapshot["metrics"]["drawdown_ratio"] == 0.2
    assert spy_cache.halt_snapshot["triggers"]["drawdown"] is True
    assert "回撤率 20.00% ≥ 阈值 5.00%" in spy_cache.halt_snapshot["active_reasons"]


def test_next_weekend_resume_tracks_cme_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = GlobalRiskRuntime(
        settings=RiskServiceSettings(),
        redis_manager=SimpleNamespace(),
        pubsub=SimpleNamespace(),
        orders_client=None,
    )

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 3, 13, 15, 30)
            if tz is not None:
                return base.replace(tzinfo=tz)
            return base

    monkeypatch.setattr("src.risk_service.global_state.datetime", _FrozenDateTime)

    boundary = runtime._next_weekend_resume_utc()

    boundary_local = boundary.astimezone(runtime._tz)
    assert boundary_local.weekday() == 6
    assert (boundary_local.hour, boundary_local.minute) == (18, 0)



@pytest.mark.asyncio
async def test_weekend_liquidation_never_writes_global_risk_halt_or_alert(monkeypatch):
    from unittest.mock import AsyncMock
    from dataclasses import replace
    import src.risk_service.global_state as module
    friday = datetime(2026, 10, 30, 19, 30, tzinfo=timezone.utc)
    class Friday(datetime):
        @classmethod
        def now(cls, tz=None): return friday.astimezone(tz) if tz else friday.replace(tzinfo=None)
    monkeypatch.setattr(module, 'datetime', Friday)
    runtime = GlobalRiskRuntime(settings=RiskServiceSettings(), redis_manager=SimpleNamespace(), pubsub=SimpleNamespace(), orders_client=None)
    runtime._cache = SimpleNamespace(active_scope=AsyncMock(return_value='scope'),
        get_weekend_force_close_token=AsyncMock(return_value=None),set_weekend_force_close_token=AsyncMock(),
        set_halt_until=AsyncMock())
    runtime._load_account_settings=AsyncMock(return_value=replace(module.default_account_risk_settings(), weekend_force_close=True))
    runtime._orders_client=SimpleNamespace(cancel_all=AsyncMock())
    runtime._force_close_all_cached_positions=AsyncMock(return_value=0)
    runtime._persist_halt_snapshot=AsyncMock()
    runtime._publish_global_halt_notification=AsyncMock()
    runtime._arm_weekend_close=AsyncMock()
    await runtime._weekend_close('scope')
    runtime._orders_client.cancel_all.assert_awaited_once_with(reason='weekend_force_close')
    runtime._cache.set_weekend_force_close_token.assert_awaited_once_with('2026-10-30')
    runtime._cache.set_halt_until.assert_not_awaited()
    runtime._persist_halt_snapshot.assert_not_awaited()
    runtime._publish_global_halt_notification.assert_not_awaited()
