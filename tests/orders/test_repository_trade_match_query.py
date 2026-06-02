from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.orders.repository import OrderRepository


@pytest.mark.asyncio
async def test_find_candidates_for_trade_match_includes_created_at_window_when_order_timestamp_exists():
    session_factory = MagicMock()
    repository = OrderRepository(session_factory=session_factory)
    repository._orders_columns = {
        "id",
        "symbol",
        "account",
        "side",
        "status",
        "is_deleted",
        "executed_at",
        "order_timestamp",
        "created_at",
    }

    repository.fetch_all = AsyncMock(return_value=[])

    await repository.find_candidates_for_trade_match(
        symbols=["MES"],
        account=None,
        side=None,
        event_time=datetime(2026, 5, 6, 12, 5, 5, tzinfo=timezone.utc),
        window=timedelta(minutes=5),
        limit=25,
        include_inactive=True,
    )

    repository.fetch_all.assert_awaited_once()
    sql = repository.fetch_all.await_args.args[0]

    assert "executed_at BETWEEN ? AND ?" in sql
    assert "order_timestamp BETWEEN ? AND ?" in sql
    assert "created_at BETWEEN ? AND ?" in sql


@pytest.mark.asyncio
async def test_find_candidates_for_trade_match_allows_local_orders_without_account():
    repository = OrderRepository(session_factory=MagicMock())
    repository._orders_columns = {
        "id",
        "symbol",
        "account",
        "side",
        "status",
        "is_deleted",
        "executed_at",
        "order_timestamp",
        "created_at",
    }
    repository.fetch_all = AsyncMock(return_value=[])

    await repository.find_candidates_for_trade_match(
        symbols=["MNQ"],
        account="DU9956252",
        side=None,
        event_time=datetime(2026, 6, 2, 0, 10, 8, tzinfo=timezone.utc),
        window=timedelta(minutes=30),
        limit=25,
        include_inactive=True,
    )

    sql = repository.fetch_all.await_args.args[0]
    params = repository.fetch_all.await_args.args[1]

    assert "(account = ? OR account IS NULL OR account = '')" in sql
    assert "DU9956252" in params


@pytest.mark.asyncio
async def test_find_commission_backfill_candidates_allows_local_orders_without_account():
    repository = OrderRepository(session_factory=MagicMock())
    repository._orders_columns = {
        "id",
        "symbol",
        "account",
        "status",
        "commission",
        "executed_at",
        "created_at",
    }
    repository.fetch_all = AsyncMock(return_value=[])

    await repository.find_commission_backfill_candidates(
        symbols=["MNQ"],
        account="DU9956252",
        event_time=datetime(2026, 6, 2, 0, 10, 8, tzinfo=timezone.utc),
        window=timedelta(minutes=30),
        limit=50,
    )

    sql = repository.fetch_all.await_args.args[0]
    params = repository.fetch_all.await_args.args[1]

    assert "(account = ? OR account IS NULL OR account = '')" in sql
    assert "DU9956252" in params
