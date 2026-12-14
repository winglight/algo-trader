"""Peer subscription errors cannot stop Risk's own event consumers."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.market_runtime import MarketSubscriptionRuntime
from src.risk_service.session_runtime import SessionRiskRuntime
from tests.risk_service.test_exposure_account_collector_scheduling import fixture
from tests.risk_service.test_options_runtime_events import Signals, Source, runtime
from tests.orders.test_options_groups_mariadb import inputs
from tests.orders.test_options_journal_push import until


class RecoveredSignals(Signals):
    def __init__(self):
        super().__init__()
        self.opened = 0
    async def open(self):
        self.opened += 1
        if self.opened == 1:
            raise OptionDomainError('PEER_SUBSCRIPTION_NOT_READY', 'Peer source unavailable.')
        return self


@pytest.mark.asyncio
async def test_guardian_subscription_refusal_recovers_without_explicit_restart_or_idle_reads():
    actor = runtime()
    actor.signals = RecoveredSignals()
    task = asyncio.create_task(actor.changes())
    try:
        await until(lambda: actor.signals.reads == 1)
        assert actor.signals.opened == 2 and actor.transport_ready and actor.ready.is_set()
        assert not task.done()
        assert actor.guardian.repository.active.await_count == 1
        for _ in range(20):
            await asyncio.sleep(0)
        assert actor.guardian.repository.active.await_count == 1
        actor.guardian.account.snapshot.assert_not_awaited()
        actor.signals.notify('orders.options.facts', 'account')
        await until(lambda: actor.guardian.repository.active.await_count == 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.close()
    assert task.cancelled()


@pytest.mark.asyncio
async def test_budget_subscription_refusal_recovers_and_only_replays_retained_evidence_once():
    _, _, collector, _, reads, calls = fixture()
    collector.signals = RecoveredSignals()
    task = asyncio.create_task(collector.run())
    try:
        await until(lambda: collector.signals.reads == 1)
        assert collector.signals.opened == 2 and len(calls) == 2
        assert all(not refresh for _, refresh in calls) and not task.done()
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(reads) == 1 and len(calls) == 2
        collector.signals.notify('options.account', '0001')
        await until(lambda: len(calls) == 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_quote_source_refusal_clears_old_coverage_and_recovers_only_from_each_new_leg(monkeypatch):
    actor = runtime()
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    disconnect = asyncio.Event()
    closed = []
    async def first():
        try:
            for leg in spec.legs:
                instant = utc_string(datetime.now(timezone.utc))
                yield 'OPTION', N(canonical_id=leg.contract.contract_id, quote_at=instant, received_at=instant)
            await disconnect.wait()
            raise OptionDomainError('PEER_QUOTE_SCOPE_NOT_READY', 'Quote source unavailable.')
        finally:
            closed.append('first')
    recovered = Source()
    source = Mock(side_effect=[first(), recovered])
    monkeypatch.setattr('src.risk_service.options_runtime.plan_market_changes', source)
    # A failed diagnostic write must not kill quote recovery either.
    actor.failure = AsyncMock(side_effect=ConnectionError('diagnostic DB unavailable'))
    actor.watch('session', spec)
    try:
        await until(lambda: actor.has_quotes('session'))
        assert 'session' in actor.covered
        last_book = actor.latest_option_quotes['session'].copy()
        disconnect.set()
        await until(lambda: source.call_count == 2)
        assert closed == ['first'] and not actor.watchers['session'].done()
        assert not actor.has_quotes('session') and 'session' not in actor.covered
        assert actor.quote_times['session'] == {}
        assert actor.latest_option_quotes['session'] == last_book
        for leg in spec.legs[:-1]:
            instant = utc_string(datetime.now(timezone.utc))
            recovered.queue.put_nowait(('OPTION', N(canonical_id=leg.contract.contract_id, quote_at=instant, received_at=instant)))
        await until(lambda: len(actor.quote_times['session']) == len(spec.legs)-1)
        assert not actor.has_quotes('session') and 'session' not in actor.covered
        leg = spec.legs[-1]
        instant = utc_string(datetime.now(timezone.utc))
        recovered.queue.put_nowait(('OPTION', N(canonical_id=leg.contract.contract_id, quote_at=instant, received_at=instant)))
        await until(lambda: actor.has_quotes('session'))
        assert 'session' in actor.covered
        actor.guardian.account.snapshot.assert_not_awaited()
    finally:
        await actor.close()
    assert recovered.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['session', 'market'])
async def test_risk_shared_subscription_workers_survive_peer_refusal_and_preserve_own_runtime(kind):
    signals = RecoveredSignals()
    if kind == 'session':
        service = N(enforce_no_overnight_positions=AsyncMock(), _spec_runtime_registry=None)
        actor = SessionRiskRuntime(service, signals)
        process = service.enforce_no_overnight_positions
        active = lambda: service._session_runtime
    else:
        service = N(_market_data_owner_id='risk', _market_closed_until={},
            _unsupported_rule_subscriptions=set(), recover_market_data_subscriptions=AsyncMock())
        actor = MarketSubscriptionRuntime(service, signals)
        process = service.recover_market_data_subscriptions
        active = lambda: service._market_subscription_runtime
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: signals.reads == 1)
        assert signals.opened == 2 and active() is actor and not task.done()
        assert process.await_count == 1
        for _ in range(20):
            await asyncio.sleep(0)
        assert process.await_count == 1
        signals.notify('runtime.resync')
        await until(lambda: process.await_count == 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and active() is None
