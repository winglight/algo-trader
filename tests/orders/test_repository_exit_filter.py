from __future__ import annotations

import pytest

from src.orders.models import OrderQuery, PositionEffect
from src.orders.repository import OrderRepository


@pytest.mark.asyncio
async def test_position_effect_filter_is_applied_to_list_and_count(monkeypatch) -> None:
    repository = OrderRepository(session_factory=lambda: None)

    async def available_columns() -> set[str]:
        return {"position_effect"}

    monkeypatch.setattr(repository, "_get_available_columns", available_columns)
    where_sql, params = await repository._build_filters(
        OrderQuery(
            position_effects=(
                PositionEffect.CLOSE,
                PositionEffect.REDUCE,
                PositionEffect.REVERSE,
            )
        )
    )

    assert where_sql == "position_effect IN (?, ?, ?)"
    assert params == ["CLOSE", "REDUCE", "REVERSE"]


@pytest.mark.asyncio
async def test_adapter_filter_is_applied_to_account_risk_order_queries(monkeypatch) -> None:
    repository = OrderRepository(session_factory=lambda: None)

    async def available_columns() -> set[str]:
        return {"adapter_id"}

    monkeypatch.setattr(repository, "_get_available_columns", available_columns)
    where_sql, params = await repository._build_filters(OrderQuery(adapter_id="ibkr_paper"))

    assert where_sql == "adapter_id = ?"
    assert params == ["ibkr_paper"]
