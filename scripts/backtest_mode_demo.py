#!/usr/bin/env python3
"""Demonstrate switching strategy orders between live and backtest modes."""

from __future__ import annotations

import asyncio
import json

from src.backtest_service.integration import (
    OrdersClientResolver,
    StrategyControlClient,
    StrategyRunRepository,
    StrategySessionManager,
)
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.strategy.base import BaseStrategy, StrategyManager


class DemoOrdersClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._base_url_resolver = None

    def set_base_url_resolver(self, resolver) -> None:
        self._base_url_resolver = resolver


class DemoStrategy(BaseStrategy):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.cooldown_seconds = 5.0
        self.signal_frequency_seconds = 15.0
        self.set_parameter_definitions(
            {
                "cooldown_seconds": {"type": "float", "default": 5.0},
                "signal_frequency_seconds": {"type": "float", "default": 15.0},
            }
        )


async def main() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = engine.session_factory()

    async with session_factory() as session:
        await session.execute(
            """
            CREATE TABLE strategy_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT UNIQUE NOT NULL,
                strategy_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                parameters TEXT NOT NULL,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            )
            """
        )

    strategy_manager = StrategyManager()
    strategy_manager.register(DemoStrategy(name="demo"))

    orders_client = DemoOrdersClient("http://live/orders")
    resolver = OrdersClientResolver(orders_client, live_endpoint="http://live/orders")
    run_repository = StrategyRunRepository(
        session_factory, retry_policy=settings.retry_policy
    )
    session_manager = StrategySessionManager(strategy_manager, run_repository)
    control = StrategyControlClient(
        strategy_manager,
        session_manager,
        resolver,
        backtest_orders_url="http://backtest/orders",
    )

    print("Before run")
    print(f"  Orders URL: {orders_client.base_url}")
    print(
        f"  Cooldown seconds: {strategy_manager.get('demo').cooldown_seconds}"
    )

    context = control.prepare_strategy(
        "demo-run",
        "demo",
        parameters={"cooldown_seconds": 1.0},
    )

    async with context:
        print("\nDuring run")
        print(f"  Orders URL: {orders_client.base_url}")
        strategy = strategy_manager.get("demo")
        print(f"  Cooldown seconds: {strategy.cooldown_seconds}")
        print(f"  Signal frequency seconds: {strategy.signal_frequency_seconds}")

    print("\nAfter run")
    print(f"  Orders URL: {orders_client.base_url}")
    restored = strategy_manager.get("demo")
    print(f"  Cooldown seconds: {restored.cooldown_seconds}")
    print(f"  Signal frequency seconds: {restored.signal_frequency_seconds}")

    async with session_factory() as session:
        result = await session.execute("SELECT status, parameters FROM strategy_runs")
        rows = result.fetchall()
    print("\nRecorded strategy runs:")
    for row in rows:
        params = json.loads(row["parameters"])
        print(
            f"  status={row['status']} cooldown={params.get('cooldown_seconds')}"
        )

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
