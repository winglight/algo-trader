import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest

from src.risk_service.session_runtime import SessionRiskRuntime
from src.risk_service.service import RiskService
from src.risk_service.config import RiskServiceSettings
from src.risk_service.state import PositionState
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry
from tests.risk_service.test_no_overnight_positions import record
from tests.risk_service.test_options_runtime_events import Signals
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_flat_spec_uses_qualified_calendar_on_runner_recovery_before_first_position():
    item = record(windows=None)
    item.metadata["sessionCalendarSources"] = [{"symbol":"MNQ", "session":"ETH",
                                                 "contractIdentity":{"contractId":123}}]
    service = RiskService(RiskServiceSettings())
    registry = SpecRiskRuntimeRegistry()
    registry.register(item)
    service._spec_runtime_registry = registry
    service.enforce_no_overnight_positions = AsyncMock()
    now = datetime.now(timezone.utc)
    window = {"symbol":"MNQ", "sessionOpen":now.isoformat(),
              "sessionClose":(now + timedelta(hours=1)).isoformat()}
    loader = AsyncMock(side_effect=[ConnectionError("offline"), [window]])
    loader.invalidate = Mock()
    service.set_session_calendar_loader(loader)
    signals = Signals()
    actor = SessionRiskRuntime(service, signals)
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: loader.await_count == 1)
        assert not actor.timers and not item.metadata.get("sessionWindows")
        signals.notify("runner.connection")
        await until(lambda: bool(actor.timers))
        assert item.metadata["sessionWindows"] == [window]
        signals.notify("risk.strategy.positions")
        await until(lambda: service.enforce_no_overnight_positions.await_count == 3)
        assert loader.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_session_worker_blocks_between_financial_policy_and_connection_events_and_ignores_own_outputs():
    service = N(enforce_no_overnight_positions=AsyncMock(), _spec_runtime_registry=SpecRiskRuntimeRegistry())
    signals = Signals()
    actor = SessionRiskRuntime(service, signals)
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: signals.reads == 1)
        service.enforce_no_overnight_positions.assert_awaited_once()
        signals.notify('risk.options.state')
        signals.notify('options.account')
        await until(lambda: signals.reads == 3)
        assert service.enforce_no_overnight_positions.await_count == 1
        for index, topic in enumerate(('risk.strategy.policy', 'risk.strategy.positions', 'orders.cash.native', 'runner.options.context'), 2):
            signals.notify(topic)
            await until(lambda: service.enforce_no_overnight_positions.await_count == index)
        service.enforce_no_overnight_positions.side_effect = ConnectionError('native calendar unavailable')
        signals.notify('risk.strategy.deadline')
        await until(lambda: service.enforce_no_overnight_positions.await_count == 6)
        for _ in range(20): await asyncio.sleep(0)
        assert service.enforce_no_overnight_positions.await_count == 6
        service.enforce_no_overnight_positions.side_effect = None
        RiskService.request_session_review(service)
        await until(lambda: service.enforce_no_overnight_positions.await_count == 7)
        service.enforce_no_overnight_positions.assert_awaited_with(discover=True)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not actor.timers and service._session_runtime is None


@pytest.mark.asyncio
async def test_native_calendar_cutoff_fires_without_any_price_and_is_not_rearmed_as_a_poll():
    now = datetime.now(timezone.utc)
    window = {'sessionOpen':(now-timedelta(hours=1)).isoformat(), 'sessionClose':(now+timedelta(milliseconds=40)).isoformat(), 'symbol':'MNQ'}
    item = record(windows=[window])
    item.risk_management_spec.rules['position'][0]['params'] = {'noEntryBeforeCloseMinutes':0, 'forceCloseBeforeCloseMinutes':0}
    registry = SpecRiskRuntimeRegistry()
    registry.register(item)
    service = N(enforce_no_overnight_positions=AsyncMock(), _spec_runtime_registry=registry)
    signals = Signals()
    actor = SessionRiskRuntime(service, signals)
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: service.enforce_no_overnight_positions.await_count == 2)
        assert not actor.timers
        for _ in range(20): await asyncio.sleep(0)
        assert service.enforce_no_overnight_positions.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_price_time_and_indicator_updates_do_not_wake_session_native_collection():
    service = RiskService(RiskServiceSettings())
    signals = N(notify=Mock())
    service._session_runtime = N(signals=signals)
    position = PositionState(symbol='MNQ', quantity=1, avg_cost=10, account='a', contract_id=123)
    service.session_positions_changed([position])
    signals.notify.assert_called_once_with('risk.strategy.positions')
    signals.notify.reset_mock()
    position.updated_at = datetime.now(timezone.utc)
    position.session_progress = .7
    position.daily_atr = 12
    service.session_positions_changed([position])
    signals.notify.assert_not_called()
    position.quantity = 2
    service.session_positions_changed([position])
    signals.notify.assert_called_once_with('risk.strategy.positions')
    signals.notify.reset_mock()
    service.session_positions_changed([])
    signals.notify.assert_called_once_with('risk.strategy.positions')
