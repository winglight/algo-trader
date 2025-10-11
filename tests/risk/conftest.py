from __future__ import annotations

from typing import Any

import pytest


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
