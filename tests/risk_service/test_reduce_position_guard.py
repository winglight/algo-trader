from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Mapping

import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.orders import OrderSource, OrderStatus
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import (
    RiskService,
    _CloseOrderGuard,
    _PendingOrder,
    _ReduceOrderGuard,
)
from src.risk_service.state import RiskStateStore
from ati_shared_sdk.common.strategy_orders_api import OrderSubmissionRequest


@pytest.fixture(autouse=True)
def _force_market_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        RiskService,
        "_is_submission_market_open",
        staticmethod(lambda _submission: (True, None)),
    )


class _DummyOrdersClient:
    def __init__(self) -> None:
        self.submissions: list[OrderSubmissionRequest] = []
        self.orders_payload: dict[str, object] = {"items": []}
        self.submit_response: dict[str, object] | None = None

    async def submit_order(self, submission: OrderSubmissionRequest):
        self.submissions.append(submission)
        if self.submit_response is not None:
            return self.submit_response
        return {"id": len(self.submissions), "status": "Submitted"}

    async def list_orders(self, _params):
        return self.orders_payload


class _DummyPositionsSnapshot:
    def __init__(self, payload: Mapping[str, object]) -> None:
        self._payload = payload

    def model_dump(self, *, mode: str = "python") -> Mapping[str, object]:
        return self._payload


class _DummyAccountClient:
    def __init__(
        self,
        payload: Mapping[str, object] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.payload = payload or {}
        self.error = error
        self.calls: list[bool] = []

    async def fetch_positions(self, *, refresh: bool = False):
        self.calls.append(refresh)
        if self.error is not None:
            raise self.error
        return _DummyPositionsSnapshot(self.payload)


class _DummyRedisClient:
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def get(self, key: str):
        return self._store.get(key)

    async def set(self, key: str, value: str, **_: object):
        self._store[key] = value
        return True

    async def delete(self, key: str):
        self._store.pop(key, None)
        return 1


class _DummyRedisManager:
    def __init__(self, client: _DummyRedisClient) -> None:
        self._client = client

    async def get_client(self):
        return self._client


def _reduce_pending_order(*, side: OrderSide, quantity: float) -> _PendingOrder:
    action = RiskAction(
        action=RiskActionType.REDUCE_POSITION,
        symbol="M2K",
        side=side,
        quantity=quantity,
        description="Reduce position to comply with limit",
    )
    event = RiskEvent(
        rule_id="13",
        symbol="M2K",
        message="Position breaches net limit",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
        metrics={"position": float(quantity), "target_position": 1.0, "excess": float(quantity - 1.0)},
        actions=(action,),
    )
    submission = OrderSubmissionRequest(
        symbol="M2K",
        side=side,
        quantity=quantity,
        order_source=OrderSource.RISK,
    )
    return _PendingOrder(event=event, action=action, submission=submission)


def _close_pending_order(*, side: OrderSide, quantity: float) -> _PendingOrder:
    action = RiskAction(
        action=RiskActionType.CLOSE_POSITION,
        symbol="M2K",
        side=side,
        quantity=quantity,
        description="Exit position due to risk rule",
    )
    event = RiskEvent(
        rule_id="13",
        symbol="M2K",
        message="Stop loss triggered",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
        actions=(action,),
    )
    submission = OrderSubmissionRequest(
        symbol="M2K",
        side=side,
        quantity=quantity,
        order_source=OrderSource.RISK,
    )
    return _PendingOrder(event=event, action=action, submission=submission)


def _close_pending_stock_order(*, side: OrderSide, quantity: float) -> _PendingOrder:
    action = RiskAction(
        action=RiskActionType.CLOSE_POSITION,
        symbol="SPY",
        side=side,
        quantity=quantity,
        description="Exit stock position due to risk rule",
    )
    event = RiskEvent(
        rule_id="spy-exit",
        symbol="SPY",
        message="Position breaches net limit",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
        actions=(action,),
    )
    submission = OrderSubmissionRequest(
        symbol="SPY",
        side=side,
        quantity=quantity,
        order_source=OrderSource.RISK,
        exchange="SMART",
        primary_exchange="ARCA",
        sec_type="STK",
    )
    return _PendingOrder(event=event, action=action, submission=submission)


@pytest.mark.asyncio
async def test_reduce_position_recomputes_side_from_live_position() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -15,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                    "local_symbol": "M2KM6",
                    "contract_id": 123456,
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_reduce_pending_order(side=OrderSide.SELL, quantity=14.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.side is OrderSide.BUY
    assert submission.quantity == 14.0
    assert submission.account == "DU123"
    assert submission.local_symbol == "M2KM6"
    assert submission.contract_fingerprint == "conid:123456"


@pytest.mark.asyncio
async def test_reduce_position_skips_duplicate_when_position_is_unchanged() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 5,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                    "local_symbol": "M2KM6",
                    "contract_id": 987654,
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._reduce_order_guards[service._reduce_order_guard_key("M2K", "DU123")] = _ReduceOrderGuard(
        observed_position=5.0,
        target_abs=1.0,
        submitted_at=datetime.now(timezone.utc),
        account="DU123",
    )
    service._order_queue.append(_reduce_pending_order(side=OrderSide.SELL, quantity=4.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_reduce_position_blocks_when_position_snapshot_is_stale() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    updated_at = datetime.now(timezone.utc) - timedelta(seconds=45)
    await state_store.update_positions(
        {
            "updated_at": updated_at.isoformat(),
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 5,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ],
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            position_snapshot_stale_seconds=15.0,
            position_snapshot_restart_url=None,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_reduce_pending_order(side=OrderSide.SELL, quantity=4.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []
    summary = await service.exit_engine_summary(symbol="M2K", limit=1)
    assert summary["logs"][0]["details"]["reason"] == "position_snapshot_stale"


@pytest.mark.asyncio
async def test_close_position_recomputes_side_from_live_position() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                    "local_symbol": "M2KM6",
                    "contract_id": 987654,
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=1.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.side is OrderSide.BUY
    assert submission.quantity == 2.0
    assert submission.account == "DU123"
    assert submission.local_symbol == "M2KM6"
    assert submission.contract_fingerprint == "conid:987654"


@pytest.mark.asyncio
async def test_close_position_blocks_when_active_risk_exit_order_exists() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 1,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    orders.orders_payload = {
        "items": [
            {
                "id": 99,
                "command_id": "risk:M2K:active",
                "side": "SELL",
                "status": "Submitted",
                "account": "DU123",
                "raw_payload": {
                    "metadata": {
                        "close_position": True,
                        "reduce_only": True,
                    }
                },
            }
        ]
    }
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=1.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_close_position_ignores_auto_inactive_zombie_exit_order() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 1,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    orders.orders_payload = {
        "items": [
            {
                "id": 99,
                "command_id": "risk:M2K:zombie",
                "side": "SELL",
                "status": "Submitted",
                "account": "DU123",
                "rejection_reason": "Auto-inactive: zombie order (no broker ID)",
                "raw_payload": {
                    "metadata": {
                        "close_position": True,
                        "reduce_only": True,
                    }
                },
            }
        ]
    }
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=1.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    assert orders.submissions[0].side is OrderSide.SELL
    assert orders.submissions[0].quantity == 1.0


@pytest.mark.asyncio
async def test_close_stock_position_keeps_smart_route_after_live_position_refresh() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "SPY",
                    "position": 70,
                    "avg_cost": 756,
                    "account": "DU123",
                    "sec_type": "STK",
                    "exchange": "ARCA",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_close_pending_stock_order(side=OrderSide.SELL, quantity=20.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    assert orders.submissions[0].exchange == "SMART"
    assert orders.submissions[0].primary_exchange == "ARCA"
    assert orders.submissions[0].sec_type == "STK"


@pytest.mark.asyncio
async def test_close_position_skips_duplicate_when_position_is_unchanged() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=-2.0,
        side=OrderSide.BUY,
        submitted_at=datetime.now(timezone.utc),
        submitted_quantity=2.0,
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.BUY, quantity=2.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_close_position_recovers_stale_snapshot_before_submitting() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    updated_at = datetime.now(timezone.utc) - timedelta(seconds=45)
    await state_store.update_positions(
        {
            "updated_at": updated_at.isoformat(),
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ],
        }
    )
    orders = _DummyOrdersClient()
    refreshed_at = datetime.now(timezone.utc)
    account = _DummyAccountClient(
        {
            "updated_at": refreshed_at.isoformat(),
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ],
        }
    )
    service = RiskService(
        RiskServiceSettings(position_snapshot_stale_seconds=15.0),
        state_store=state_store,
        orders_client=orders,
    )
    service.set_account_client(account)
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=2.0))

    await service._process_order_queue(orders)

    assert account.calls == [True]
    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.side is OrderSide.SELL
    assert submission.quantity == pytest.approx(2.0)
    assert submission.account == "DU123"


@pytest.mark.asyncio
async def test_close_position_requests_restart_when_stale_recovery_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    updated_at = datetime.now(timezone.utc) - timedelta(seconds=45)
    await state_store.update_positions(
        {
            "updated_at": updated_at.isoformat(),
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ],
        }
    )
    orders = _DummyOrdersClient()
    account = _DummyAccountClient(error=RuntimeError("account unavailable"))
    service = RiskService(
        RiskServiceSettings(
            position_snapshot_stale_seconds=15.0,
            position_snapshot_restart_url=(
                "http://service-watchdog:8110/watchdog/actions/services/risk/restart"
            ),
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service.set_account_client(account)
    restart_requests: list[dict[str, str]] = []

    async def _record_restart(*, symbol: str, reason: str) -> bool:
        restart_requests.append({"symbol": symbol, "reason": reason})
        return True

    monkeypatch.setattr(service, "_request_risk_service_restart", _record_restart)
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=2.0))

    await service._process_order_queue(orders)

    assert account.calls == [True]
    assert orders.submissions == []
    assert restart_requests == [
        {
            "symbol": "M2K",
            "reason": "close_position_snapshot_stale:account_refresh_failed",
        }
    ]
    summary = await service.exit_engine_summary(symbol="M2K", limit=5)
    assert any(
        item["event"] == "exit.order.blocked"
        and item["details"]["reason"] == "position_snapshot_stale"
        for item in summary["logs"]
    )


def test_exit_alert_signature_is_stable_across_price_updates() -> None:
    service = RiskService(RiskServiceSettings())

    def _event_at(price: float) -> RiskEvent:
        action = RiskAction(
            action=RiskActionType.CLOSE_POSITION,
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1.0,
            description=f"current_stop_crossed at {price}",
        )
        return RiskEvent(
            rule_id="spec-ee:deployment-1:strategy_ee",
            symbol="MNQ",
            message=(
                "Strategy EE strategy_ee requested EXIT_POSITION: "
                f"current_stop_crossed. SHORT market price {price} >= target threshold 30160.5"
            ),
            level=RiskEventLevel.CRITICAL,
            created_at=datetime.now(timezone.utc),
            metrics={
                "origin_metrics_owner_id": "spec-deployment:1",
                "deployment_id": 1,
                "ee_rule_id": "strategy_ee",
                "ee_action_type": "EXIT_POSITION",
                "ee_reason": "current_stop_crossed",
                "market_price": price,
                "breach_points": price - 30160.5,
            },
            actions=(action,),
        )

    assert service._alert_signature(_event_at(30202.5)) == service._alert_signature(  # noqa: SLF001
        _event_at(30230.0)
    )


@pytest.mark.asyncio
async def test_close_position_skips_duplicate_when_guard_account_differs_from_position_account() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 1,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", None)] = _CloseOrderGuard(
        observed_position=1.0,
        side=OrderSide.SELL,
        submitted_at=datetime.now(timezone.utc),
        submitted_quantity=1.0,
        account=None,
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=1.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_close_position_releases_guard_after_short_window_when_no_active_exit_order() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -10,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=300.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=-10.0,
        side=OrderSide.BUY,
        submitted_at=datetime.now(timezone.utc) - timedelta(seconds=45),
        submitted_quantity=10.0,
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.BUY, quantity=10.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    assert orders.submissions[0].side is OrderSide.BUY
    assert orders.submissions[0].quantity == 10.0


@pytest.mark.asyncio
async def test_close_position_retries_full_current_exposure_when_guard_has_no_active_order() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 3,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=300.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=2.0,
        side=OrderSide.SELL,
        submitted_at=datetime.now(timezone.utc) - timedelta(seconds=45),
        submitted_quantity=2.0,
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=3.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.side is OrderSide.SELL
    assert submission.quantity == 3.0


@pytest.mark.asyncio
async def test_close_position_blocks_incremental_order_during_guard_cooldown() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 3,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=300.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=2.0,
        side=OrderSide.SELL,
        submitted_at=datetime.now(timezone.utc),
        submitted_quantity=2.0,
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=3.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_close_position_does_not_store_guard_for_unfilled_terminal_response() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 3,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    orders.submit_response = {
        "id": 101,
        "status": OrderStatus.INACTIVE.value,
        "filled_quantity": 0.0,
        "remaining_quantity": 3.0,
    }
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=3.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    assert service._close_order_guards == {}
    assert service._stats_for_symbol("M2K").triggered_orders == 0
    assert service._stats_for_symbol("M2K").blocked_orders == 1
    assert any(log["event"] == "exit.order.rejected" for log in service._exit_logs)
    assert not any(log["event"] == "exit.order.submitted" for log in service._exit_logs)


@pytest.mark.asyncio
async def test_close_position_releases_stale_guard_after_extended_timeout() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -10,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=120.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=-10.0,
        side=OrderSide.BUY,
        submitted_at=datetime.now(timezone.utc) - timedelta(seconds=180),
        submitted_quantity=10.0,
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.BUY, quantity=10.0))

    await service._process_order_queue(orders)

    assert len(orders.submissions) == 1
    assert orders.submissions[0].side is OrderSide.BUY
    assert orders.submissions[0].quantity == 10.0


@pytest.mark.asyncio
async def test_close_position_keeps_blocking_stale_guard_when_active_exit_order_exists() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -10,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    orders.orders_payload = {
        "items": [
            {
                "id": 99,
                "symbol": "M2K",
                "side": "BUY",
                "status": OrderStatus.SUBMITTED.value,
                "quantity": 10.0,
                "order_source": OrderSource.RISK.value,
                "raw_payload": {"metadata": {"close_position": True, "reduce_only": True}},
            }
        ]
    }
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=120.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=-10.0,
        side=OrderSide.BUY,
        submitted_at=datetime.now(timezone.utc) - timedelta(seconds=180),
        submitted_quantity=10.0,
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.BUY, quantity=10.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_close_position_skips_duplicate_with_redis_persisted_guard() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    redis_client = _DummyRedisClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=300.0,
        ),
        state_store=state_store,
        orders_client=orders,
        redis_manager=_DummyRedisManager(redis_client),  # type: ignore[arg-type]
    )
    guard = _CloseOrderGuard(
        observed_position=-2.0,
        side=OrderSide.BUY,
        submitted_at=datetime.now(timezone.utc),
        submitted_quantity=2.0,
        account="DU123",
    )
    guard_key = service._close_order_guard_key("M2K", "DU123")
    await service._store_close_order_guard_to_redis(guard_key, guard)
    service._order_queue.append(_close_pending_order(side=OrderSide.BUY, quantity=2.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_close_position_is_blocked_while_market_closed() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": -2,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=1.0))

    next_open = datetime.now(timezone.utc) + timedelta(hours=6)
    service._is_submission_market_open = lambda _submission: (False, next_open)  # type: ignore[method-assign]

    await service._process_order_queue(orders)

    assert orders.submissions == []
    summary = await service.exit_engine_summary(symbol="M2K", limit=10)
    stats = summary["items"][0]["stats"]
    assert stats["blocked_orders"] == 1
    assert stats["intercepted_orders"] == 1


@pytest.mark.asyncio
async def test_dispatch_order_actions_prioritizes_close_over_reduce_for_same_symbol() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 14,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )

    await service._dispatch_order_actions(  # noqa: SLF001
        (
            _reduce_pending_order(side=OrderSide.SELL, quantity=12.0).event,
            _close_pending_order(side=OrderSide.SELL, quantity=14.0).event,
        )
    )

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.side is OrderSide.SELL
    assert submission.quantity == 14.0


@pytest.mark.asyncio
async def test_close_position_blocks_while_recent_reduce_guard_waits_for_position_sync() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 14,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=300.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._reduce_order_guards[service._reduce_order_guard_key("M2K", "DU123")] = _ReduceOrderGuard(
        observed_position=14.0,
        target_abs=2.0,
        submitted_at=datetime.now(timezone.utc),
        account="DU123",
    )
    service._order_queue.append(_close_pending_order(side=OrderSide.SELL, quantity=14.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []


@pytest.mark.asyncio
async def test_reduce_position_blocks_while_recent_close_guard_exists() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "M2K",
                    "position": 14,
                    "avg_cost": 2600,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(
            exit_order_guard_seconds=30.0,
            exit_order_guard_stale_seconds=300.0,
        ),
        state_store=state_store,
        orders_client=orders,
    )
    service._close_order_guards[service._close_order_guard_key("M2K", "DU123")] = _CloseOrderGuard(
        observed_position=14.0,
        side=OrderSide.SELL,
        submitted_at=datetime.now(timezone.utc),
        submitted_quantity=14.0,
        account="DU123",
    )
    service._order_queue.append(_reduce_pending_order(side=OrderSide.SELL, quantity=12.0))

    await service._process_order_queue(orders)

    assert orders.submissions == []
