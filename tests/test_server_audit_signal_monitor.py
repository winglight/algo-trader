from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.audit_signal_monitor import AuditSignalMonitor


class _Hub:
    def add_broadcast_listener(self, listener) -> None:
        self.listener = listener

    def remove_broadcast_listener(self, listener) -> None:
        if getattr(self, "listener", None) is listener:
            self.listener = None


@pytest.mark.asyncio
async def test_start_seeds_signal_monitor_without_background_runtime_polling() -> None:
    hub = _Hub()
    app = SimpleNamespace(
        state=SimpleNamespace(
            strategy_client=SimpleNamespace(
                list_strategies=AsyncMock(return_value=SimpleNamespace(strategies=[]))
            )
        )
    )
    monitor = AuditSignalMonitor(app, hub)
    monitor._refresh_subscription_snapshot = AsyncMock()  # type: ignore[method-assign]
    monitor._refresh_runtime_signals = AsyncMock()  # type: ignore[method-assign]

    snapshot = await monitor.start()

    assert snapshot["running"] is True
    monitor._refresh_subscription_snapshot.assert_awaited_once()
    monitor._refresh_runtime_signals.assert_awaited_once()
    assert monitor._refresh_task is None

    await monitor.close()
