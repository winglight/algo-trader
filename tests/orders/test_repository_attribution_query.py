from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.orders.repository import OrderRepository


@pytest.mark.asyncio
async def test_attribution_query_includes_accountless_strategy_entries(monkeypatch) -> None:
    repository = OrderRepository(session_factory=lambda: None)
    captured: dict[str, object] = {}

    async def fake_available_columns() -> set[str]:
        return {
            "status",
            "is_deleted",
            "parent_order_id",
            "symbol",
            "account",
            "executed_at",
            "created_at",
            "id",
        }

    async def fake_fetch_all(sql: str, params: list[object]) -> list[dict[str, object]]:
        captured["sql"] = sql
        captured["params"] = params
        return []

    monkeypatch.setattr(repository, "_get_available_columns", fake_available_columns)
    monkeypatch.setattr(repository, "fetch_all", fake_fetch_all)

    await repository.list_filled_orders_for_attribution(
        symbol="MNQ",
        account="DU9956252",
        executed_to=datetime(2026, 4, 24, 15, 30, tzinfo=timezone.utc),
    )

    assert "(account = ? OR account IS NULL OR account = '')" in str(captured["sql"])
    assert "DU9956252" in captured["params"]


@pytest.mark.asyncio
async def test_attribution_query_treats_empty_strategy_arrays_as_missing(monkeypatch) -> None:
    repository = OrderRepository(session_factory=lambda: None)
    captured: dict[str, object] = {}

    async def fake_available_columns() -> set[str]:
        return {
            "status",
            "is_deleted",
            "parent_order_id",
            "symbol",
            "account",
            "executed_at",
            "created_at",
            "id",
            "position_opened_at",
            "position_side",
            "entry_order_links",
            "entry_strategy_ids",
            "entry_strategy_names",
        }

    async def fake_fetch_all(sql: str, params: list[object]) -> list[dict[str, object]]:
        captured["sql"] = sql
        captured["params"] = params
        return []

    monkeypatch.setattr(repository, "_get_available_columns", fake_available_columns)
    monkeypatch.setattr(repository, "fetch_all", fake_fetch_all)

    await repository.list_filled_orders_for_attribution(only_missing=True)

    sql = str(captured["sql"])
    assert "entry_order_links = '[]'" in sql
    assert "entry_strategy_ids = '[]'" in sql
    assert "entry_strategy_names = '[]'" in sql


@pytest.mark.asyncio
async def test_attribution_query_treats_attributed_exit_without_owner_as_missing(monkeypatch) -> None:
    repository = OrderRepository(session_factory=lambda: None)
    captured: dict[str, object] = {}

    async def fake_available_columns() -> set[str]:
        return {
            "status",
            "is_deleted",
            "parent_order_id",
            "executed_at",
            "created_at",
            "id",
            "entry_strategy_ids",
            "strategy",
            "strategy_name",
            "metrics_owner_id",
        }

    async def fake_fetch_all(sql: str, params: list[object]) -> list[dict[str, object]]:
        captured["sql"] = sql
        captured["params"] = params
        return []

    monkeypatch.setattr(repository, "_get_available_columns", fake_available_columns)
    monkeypatch.setattr(repository, "fetch_all", fake_fetch_all)

    await repository.list_filled_orders_for_attribution(only_missing=True)

    sql = str(captured["sql"])
    assert "entry_strategy_ids IS NOT NULL" in sql
    assert "strategy IS NULL OR strategy = ''" in sql
    assert "strategy_name IS NULL OR strategy_name = ''" in sql
    assert "metrics_owner_id IS NULL OR metrics_owner_id = ''" in sql
