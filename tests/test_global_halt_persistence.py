from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderType
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission
from src.risk_service.config import RiskServiceSettings
from src.risk_service.global_state import GlobalRiskCache, GlobalRiskRuntime


class _FakeRedisClient:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.expire_calls: list[tuple[str, int]] = []

    async def set(self, key: str, value: Any) -> None:
        self.store[key] = value

    async def get(self, key: str) -> Any:
        return self.store.get(key)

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
async def test_order_service_reads_halt_only_for_active_adapter_scope() -> None:
    client = _FakeRedisClient()
    ib_scope = "ibkr_paper:account-a"
    alpaca_scope = "alpaca_paper:account-b"
    client.store["risk:global:adapter_scope:ibkr_paper"] = ib_scope
    client.store["risk:global:adapter_scope:alpaca_paper"] = alpaca_scope
    client.store[f"risk:global:halt:daily_active:{ib_scope}"] = "1"
    service = OrderExecutionService(
        repository=SimpleNamespace(),
        settings=OrdersServiceSettings(),
        redis_manager=_FakeRedisManager(client),
    )
    service._broker_manifest_cache = {  # noqa: SLF001
        "adapter_id": "alpaca_paper",
        "environment": "PAPER",
    }

    await service._enforce_global_risk_gate(None)

    service._broker_manifest_cache = {  # noqa: SLF001
        "adapter_id": "ibkr_paper",
        "environment": "PAPER",
    }
    with pytest.raises(OrderExecutionError, match="risk_global_halt"):
        await service._enforce_global_risk_gate(None)


@pytest.mark.asyncio
async def test_order_service_fails_closed_when_active_adapter_scope_is_missing() -> None:
    client = _FakeRedisClient()
    service = OrderExecutionService(
        repository=SimpleNamespace(),
        settings=OrdersServiceSettings(),
        redis_manager=_FakeRedisManager(client),
    )
    service._broker_manifest_cache = {  # noqa: SLF001
        "adapter_id": "alpaca_paper",
        "environment": "PAPER",
    }

    with pytest.raises(OrderExecutionError, match="risk_global_scope_unavailable"):
        await service._enforce_global_risk_gate(None)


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
async def test_adapter_switch_reset_clears_target_adapter_risk_baseline() -> None:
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

    async def bind_scope(self, *, adapter_id: str, account: str) -> str:
        self.scope = (adapter_id, account)
        return f"{adapter_id}:test"

    async def load_settings(self):
        return SimpleNamespace(
            max_drawdown_ratio=0.05,
            max_loss_streak_trades=3,
            consecutive_loss_days_threshold=2,
            daily_max_loss=None,
            single_trade_max_loss=None,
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

    async def set_loss_streak_trades(self, count: int) -> None:
        self.loss_streak_trades = count

    async def set_loss_streak_days(self, count: int) -> None:
        self.loss_streak_days = count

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
        return None

    async def set_day_date(self, date_key: str) -> None:
        self.day_date = date_key

    async def clear_day_initial_equity(self) -> None:
        self.cleared_initial_equity = True
        self.initial_equity = None

    async def clear_day_peak_equity(self) -> None:
        self.peak_equity = None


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
async def test_reset_account_risk_state_clears_halts_metrics_and_equity_baselines() -> None:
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

    assert spy_cache.halt_until is None
    assert spy_cache.daily_halt_calls[-1] == (False, None)
    assert spy_cache.halt_snapshot is None
    assert spy_cache.cleared_halt_notifications is True
    assert spy_cache.loss_streak_trades == 0
    assert spy_cache.loss_streak_days == 0
    assert spy_cache.drawdown_ratio == 0.0
    assert spy_cache.initial_equity is None
    assert spy_cache.peak_equity is None
    assert spy_cache.cleared_adapter_ids == ["alpaca_paper"]
    assert runtime._latest_positions == {}


@pytest.mark.asyncio
async def test_account_snapshot_positive_pnl_clears_stale_drawdown_baseline() -> None:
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

    assert spy_cache.drawdown_ratio == 0.0
    assert spy_cache.initial_equity == 102_075.97
    assert spy_cache.peak_equity == 102_075.97
    assert spy_cache.evaluate_calls == 1
    assert spy_cache.scope == ("ibkr_paper", "paper-account-a")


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
