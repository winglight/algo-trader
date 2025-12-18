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
    import os
    dsn = os.environ.get("MARIADB_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("Database DSN is required and must be MariaDB/MySQL.")
    settings = DatabaseSettings(dsn=dsn)
    engine = create_async_engine(settings)
    session_factory = engine.session_factory()

    async with session_factory() as session:
        await session.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_runs (
                id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(255) NOT NULL,
                strategy_id VARCHAR(255) NOT NULL,
                mode VARCHAR(32) NOT NULL,
                status VARCHAR(64) NOT NULL,
                parameters TEXT NOT NULL,
                error TEXT,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                completed_at VARCHAR(64),
                UNIQUE KEY uq_strategy_runs_run_id (run_id)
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
        rows = result.mappings().all()
    print("\nRecorded strategy runs:")
    for row in rows:
        params = json.loads(row["parameters"])
        print(
            f"  status={row['status']} cooldown={params.get('cooldown_seconds')}"
        )

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
