from __future__ import annotations

import asyncio
from typing import AsyncIterator, Iterator, Tuple

import pytest

from src.database.engine import AsyncEngine, create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.risk.repository import RiskRuleRepository


async def _create_risk_repository() -> Tuple[RiskRuleRepository, AsyncEngine]:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with engine.begin() as session:
            await session.execute(
                """
                CREATE TABLE risk_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id TEXT NOT NULL UNIQUE,
                symbol TEXT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                position_limit TEXT NULL,
                loss_limit TEXT NULL,
                stop_loss_offset REAL NULL,
                take_profit_offset REAL NULL,
                stop_loss_price REAL NULL,
                take_profit_price REAL NULL,
                max_loss_percent REAL NULL,
                max_time_span INTEGER NULL,
                trailing_stop TEXT NULL,
                auto_trailing INTEGER NOT NULL DEFAULT 0,
                atr_params TEXT NULL,
                rule_type TEXT NOT NULL DEFAULT 'fixed',
                notes TEXT NULL,
                UNIQUE(symbol),
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
                """
        )

    repository = RiskRuleRepository(session_factory)
    return repository, engine


class DummyPublisher:
    """Async publisher stub capturing messages for assertions."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, message: dict[str, Any]) -> int:
        self.messages.append((channel, message))
        return 1


@pytest.fixture
def dummy_publisher() -> DummyPublisher:
    """Provide a publisher fixture shared across risk service tests."""

    return DummyPublisher()


@pytest.fixture
def anyio_backend() -> str:
    """Force asyncio backend for anyio-powered async tests."""

    return "asyncio"


@pytest.fixture
async def risk_repository() -> AsyncIterator[RiskRuleRepository]:
    repository, engine = await _create_risk_repository()
    try:
        yield repository
    finally:
        await engine.dispose()


@pytest.fixture
def risk_repository_sync() -> Iterator[RiskRuleRepository]:
    repository, engine = asyncio.run(_create_risk_repository())
    try:
        yield repository
    finally:
        asyncio.run(engine.dispose())
