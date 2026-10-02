from __future__ import annotations

import pytest

from src.orders.strategy_performance import OrdersStrategyPerformanceRepository as StrategyPerformanceRepository


class _FakeOrders:
    def __init__(self, rows):
        self._rows = rows

    async def _build_filters(self, _query):
        return "", []

    async def fetch_all(self, _sql, _params):
        return list(self._rows)


@pytest.mark.asyncio
async def test_unattributed_exit_pnl_is_split_across_entry_strategy_owners() -> None:
    repository = StrategyPerformanceRepository(session_factory=None)
    repository._orders = _FakeOrders(  # type: ignore[assignment]
        [
            {
                "id": 1,
                "symbol": "MES",
                "side": "BUY",
                "action": "BUY",
                "quantity": 1.0,
                "filled_quantity": 1.0,
                "fill_price": 5000.0,
                "avg_fill_price": 5000.0,
                "status": "Filled",
                "order_timestamp": "2026-03-03 09:30:00",
                "executed_at": "2026-03-03 09:30:00",
                "order_source": "strategy",
                "strategy": "1",
                "strategy_name": "Dom1",
                "account": "DU1",
                "metrics_owner_id": "1",
                "created_at": "2026-03-03 09:30:00",
                "updated_at": "2026-03-03 09:30:00",
            },
            {
                "id": 2,
                "symbol": "MES",
                "side": "BUY",
                "action": "BUY",
                "quantity": 1.0,
                "filled_quantity": 1.0,
                "fill_price": 5001.0,
                "avg_fill_price": 5001.0,
                "status": "Filled",
                "order_timestamp": "2026-03-03 09:31:00",
                "executed_at": "2026-03-03 09:31:00",
                "order_source": "strategy",
                "strategy": "2",
                "strategy_name": "Dom2",
                "account": "DU1",
                "metrics_owner_id": "2",
                "created_at": "2026-03-03 09:31:00",
                "updated_at": "2026-03-03 09:31:00",
            },
            {
                "id": 3,
                "symbol": "MES",
                "side": "SELL",
                "action": "SELL",
                "quantity": 2.0,
                "filled_quantity": 2.0,
                "fill_price": 5005.0,
                "avg_fill_price": 5005.0,
                "status": "Filled",
                "order_timestamp": "2026-03-03 09:32:00",
                "executed_at": "2026-03-03 09:32:00",
                "order_source": "risk",
                "account": "DU1",
                "realized_pnl": 90.0,
                "entry_strategy_ids": '["1", "2"]',
                "entry_strategy_names": '["Dom1", "Dom2"]',
                "created_at": "2026-03-03 09:32:00",
                "updated_at": "2026-03-03 09:32:00",
            },
        ]
    )

    result = await repository.fetch_fills("1")

    assert len(result.fills) == 2
    assert result.fills[0].pnl == 0.0
    assert result.fills[1].pnl == pytest.approx(45.0)
    assert result.fills[1].quantity == pytest.approx(1.0)
    assert result.fills[1].metadata is not None
    assert result.fills[1].metadata["attribution_mode"] == "persisted_entry_allocation"
    assert result.fills[1].metadata["attributed_owners"] == ["1", "2"]
