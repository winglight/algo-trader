import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk.options import BrokerOptionBinding
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.plan_streams import subscription_transport_failed
from src.options_service.trading_runtime import LocalTradingRuntime, plan_deadlines
from tests.options_change_fixture import MemoryChangeSignals
from tests.orders.test_options_journal_push import until
from tests.orders.test_options_groups_mariadb import inputs
from tests.risk_service.test_options_runtime_events import Source


def runtime():
    signals = MemoryChangeSignals()
    service = N(repository=N(events=N(signals=signals)), run_once=AsyncMock())
    actor = LocalTradingRuntime(service)
    actor.sync = AsyncMock()
    return actor


@pytest.mark.asyncio
async def test_local_trading_is_idle_without_commands_and_does_not_react_to_self_collected_account_evidence():
    actor = runtime()
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: actor.service.run_once.await_count == 1)
        for topic in ('options.local', 'options.workspace', 'risk.options.state', 'risk.options.authority', 'options.account'):
            actor.signals.notify(topic, 'account')
        await asyncio.sleep(.03)
        assert actor.service.run_once.await_count == 1
        actor.signals.notify('options.trading', 'basket')
        await until(lambda: actor.service.run_once.await_count == 2)
        actor.service.run_once.assert_awaited_with(include_exchange=False, keys={'basket'})
        actor.signals.notify('risk.options.progress', 'account')
        await until(lambda: actor.service.run_once.await_count == 3)
        actor.signals.notify('runtime.resync')
        await until(lambda: actor.service.run_once.await_count == 4)
        actor.service.run_once.assert_awaited_with(include_exchange=False, keys=None)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_entry_window_deadline_wakes_once_without_a_timer_read_loop():
    actor = runtime()
    task = asyncio.create_task(actor.run())
    at = datetime.now(timezone.utc)+timedelta(milliseconds=20)
    try:
        await until(lambda: actor.service.run_once.await_count == 1)
        actor.schedule('entry_start', 'basket', at, 'basket')
        await until(lambda: actor.service.run_once.await_count == 2)
        for _ in range(20):
            actor.schedule('entry_start', 'basket', at, 'basket')
        await asyncio.sleep(.03)
        assert actor.service.run_once.await_count == 2 and not actor.timers
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def scheduled_spec(valid_from='2026-10-31'):
    return N(entry_policy=N(schedule=N(valid_from=valid_from, valid_to='2026-11-03', entry_start='09:30:00', entry_end='10:30:00')),
        exit_policy=N(due_at='2026-11-04T21:00:00Z'))


def test_multi_day_boundaries_follow_new_york_dst_and_do_not_scan_days_before_validity():
    values = dict(plan_deadlines(scheduled_spec(), datetime(2026, 11, 1, 16, tzinfo=timezone.utc)))
    assert values['window_start'].isoformat() == '2026-11-01T14:30:00+00:00'
    assert values['trade_date'].isoformat() == '2026-11-02T05:00:00+00:00'
    values = dict(plan_deadlines(scheduled_spec('2026-11-02'), datetime(2026, 10, 16, 12, tzinfo=timezone.utc)))
    assert values['trade_date'].isoformat() == '2026-11-02T05:00:00+00:00'
    assert plan_deadlines(scheduled_spec(), datetime(2026, 11, 5, tzinfo=timezone.utc)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('model', [False, True])
async def test_waiting_entry_uses_each_real_native_leg_and_required_spot_without_snapshot_polling(model):
    actor = runtime()
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    quotes, spot = Source(), Source()
    bindings = [BrokerOptionBinding(adapter_id='fixture', adapter_version='1', environment='paper', account_scope=target.account_id,
        canonical_id=leg.contract.contract_id, broker_contract_id=frozen.provider_contract_id, local_symbol=frozen.local_symbol,
        exchange=frozen.exchange, qualified_at=utc_string(datetime.now(timezone.utc)), metadata_version='1')
        for leg, frozen in zip(spec.legs, spec.bindings)]
    market = N(resolve=AsyncMock(return_value=N(results=[N(canonical_id=b.canonical_id, binding=b, status='EXACT') for b in bindings])),
        capabilities=AsyncMock(return_value={'feeds':['INDICATIVE'], 'default_feed':'INDICATIVE'}),
        stream_quotes=AsyncMock(return_value=quotes), stream_underlying_quotes=AsyncMock(return_value=spot), snapshot=AsyncMock())
    actor.service.proposals, actor.service.market_pubsub = N(market=market), object()
    task = asyncio.create_task(actor.watch('basket', N(spec=spec, model_policy=object() if model else None)))
    try:
        await until(lambda: market.stream_quotes.await_count == 1)
        for leg in spec.legs:
            quotes.queue.put_nowait(N(canonical_id=leg.contract.contract_id, quote_at=utc_string(datetime.now(timezone.utc))))
        if model:
            await asyncio.sleep(.03)
            assert not actor.signals.events
            spot.queue.put_nowait(N(as_of=utc_string(datetime.now(timezone.utc))))
        await until(lambda: bool(actor.signals.events))
        assert set(actor.signals.events) == {('options.trading', 'basket')}
        count = len(actor.signals.events)
        await asyncio.sleep(.03)
        assert len(actor.signals.events) == count
        market.snapshot.assert_not_awaited()
        actor.service.run_once.assert_not_awaited()
        assert market.stream_quotes.await_args.args[1].purpose == 'ENTRY'
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert quotes.closed and (spot.closed if model else True)


def test_only_actual_transport_or_stream_lease_loss_can_reconnect_on_a_timer():
    for code in ('OPTION_STREAM_GAP', 'OPTION_STREAM_LEASE_LOST', 'MARKET_TRANSPORT_UNAVAILABLE'):
        assert subscription_transport_failed(OptionDomainError(code, 'transport'))
    for code in ('OPTION_CONTEXT_REQUIRED', 'CONTRACT_BINDING_CHANGED', 'DATA_ENTITLEMENT_DENIED', 'CAPABILITY_EXPIRED'):
        assert not subscription_transport_failed(OptionDomainError(code, 'new evidence required', status=503))
