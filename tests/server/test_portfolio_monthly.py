import asyncio
import hashlib
import json
import os
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.accounting.performance import PerformanceLedger, VERSION
from ati_shared_sdk.common.http_security import get_current_user
from src.orders.models import OrderFillRecord
from src.orders.repository import OrderRepository
from src.server.portfolio_monthly import MonthlyEvidence, MonthlyPortfolio, PortfolioScope, month_due, monthly_report
from src.server.routes.portfolio import router


MONTH = date(2026, 11, 1)
DAYS = tuple(date(2026, 11, day) for day in (25, 27, 30))
ACCOUNT = hashlib.sha256(b'ordinary-native-account').hexdigest()
OPTION_ACCOUNT = hashlib.sha256(b'option-account').hexdigest()
DEPLOYMENT = dict(account=ACCOUNT, deployment_id=5, version_id=42)


def scope_for(days=DAYS):
    return PortfolioScope.model_validate(dict(
        environment='PAPER', ordinary=[dict(**DEPLOYMENT, adapter='ib', starts=days[0], ends=days[-1])],
        options=[dict(account=OPTION_ACCOUNT, strategy_version='QQQ-test-version', starts=days[0], ends=days[-1])],
    ))


def option_reports(amounts=(262, -8, 300), days=DAYS):
    source = dict(environment='PAPER', account_fingerprint=OPTION_ACCOUNT, strategy_version='QQQ-test-version',
                  planned_days=[day.isoformat() for day in days], observations=[
                      dict(day=day.isoformat(), known_net_cash=str(amount), net_cash=str(amount))
                      for day, amount in zip(days, amounts, strict=True)])
    return [dict(environment='PAPER', session_pnl=dict(environment='PAPER', schema='ati.options-session-pnl/v1',
                                                      sources=[source]))]


def order(identity, day, side, price, commission, **fields):
    return dict(adapter_execution_id=str(identity), order_id=identity, adapter_id='ib', account='ordinary-native-account',
                instrument_id='stock:X', symbol='X', sec_type='STK', currency='USD', commission_currency='USD', side=side,
                quantity=1, price=price, metrics_owner_id='spec-deployment:5', commission=commission,
                fill_time=f'{day}T15:00:00Z', package_version_id=42) | fields


def ledger(rows):
    return PerformanceLedger(rows).to_read_model() | {
        'accountScope': dict(adapterId='ib', fingerprint=ACCOUNT, environment='PAPER'),
    }


def monthly_evidence(days, marks=None):
    marks = marks or {}
    return MonthlyEvidence.model_validate(dict(ordinary=[dict(
        **DEPLOYMENT, day=day, callback_coverage_reference=f'local-receipts:{day}', closing_prices=marks.get(day, {}),
    ) for day in days], operating_costs={day: dict(amount='5', reference='allocated-invoice') for day in days}))


def test_combined_report_counts_idle_half_day_and_preserves_independent_costs():
    scope = scope_for()
    scope.verify_month(MONTH)
    first, closing, last = DAYS
    observed_close = scope.ordinary[0].sessions()[0].closes_at
    assert scope.ordinary[0].sessions()[1].closes_at.isoformat() == '2026-11-27T18:00:00+00:00'
    assert month_due(MONTH).isoformat() == '2026-12-01T08:00:00-05:00'
    evidence = monthly_evidence(DAYS, {first: {'stock:X': dict(price='139', as_of=observed_close, reference='retained-bar')}})
    evidence.verify_scope(scope)
    exit_order = order(2, closing, 'SELL', 148, 1, entry_order_links=[{'order_id': 1, 'quantity': 1}])
    executions = [order(1, first, 'BUY', 100, 1), exit_order, exit_order,
                  order(3, last, 'BUY', 100, None, metrics_owner_id='MANUAL'),
                  order(4, last, 'BUY', 100, None, package_version_id=43)]
    report = monthly_report(MONTH, scope, evidence, ledger(executions), option_reports())

    assert report['planned_days'] == 3
    assert [row['trading']['net'] for row in report['days']] == [Decimal(300), Decimal(0), Decimal(300)]
    assert report['average_net'] == Decimal(200)
    assert report['average_after_all_costs'] == Decimal(195)
    assert report['meets_target'] is True

    pending = monthly_report(MONTH, scope, evidence, ledger([executions[0], exit_order | {'commission': None}]),
                             option_reports())
    assert pending['known_net'] == Decimal(601)
    assert pending['meets_target'] is None

    wrong_account = ledger(executions)
    wrong_account['accountScope']['environment'] = 'LIVE'
    partial = monthly_report(MONTH, scope, evidence, wrong_account, option_reports())
    assert partial['incomplete_days'] == 3 and partial['known_net'] == Decimal(554)
    assert partial['average_net'] is None and len(partial['unavailable_sources']) == 1

    missing_costs = evidence.model_copy(update={'operating_costs': {}})
    result = monthly_report(MONTH, scope, missing_costs, ledger(executions), option_reports())
    assert result['average_net'] == Decimal(200) and result['average_after_all_costs'] is None

    unattributed = order(5, last, 'SELL', 150, 1, package_version_id=None,
                         entry_order_links=[{'order_id': 999, 'quantity': 1}])
    report = monthly_report(MONTH, scope, evidence, ledger([*executions, unattributed]), option_reports())
    assert report['planned_days'] == 3 and report['known_net'] == Decimal(600)
    assert report['incomplete_days'] == 1 and report['meets_target'] is None


def test_previous_close_sets_opening_inventory_without_counting_prior_month():
    previous_day, closing = date(2026, 11, 30), date(2026, 12, 1)
    previous_scope, scope = scope_for((previous_day,)), scope_for((closing,))
    mark_at = previous_scope.ordinary[0].sessions()[0].closes_at
    previous_evidence = monthly_evidence([previous_day], {previous_day: {
        'stock:X': dict(price='130', as_of=mark_at, reference='prior-close'),
    }})
    orders = ledger([order(1, previous_day, 'BUY', 100, 1), order(2, closing, 'SELL', 150, 1,
                     entry_order_links=[{'order_id': 1, 'quantity': 1}])])
    options = option_reports((0,), (closing,))
    result = monthly_report(closing, scope, monthly_evidence([closing]), orders, options,
                            (previous_scope, previous_evidence))
    assert result['planned_days'] == 1 and result['net'] == Decimal(19)
    assert monthly_report(closing, scope, monthly_evidence([closing]), orders, options)['net'] is None
    assert monthly_report(closing, scope, monthly_evidence([closing]), orders, [])['net'] is None


@pytest.mark.asyncio
async def test_monthly_worker_uses_source_contracts_and_reads_only_completed_months():
    native = AsyncMock(return_value=ledger([]))
    app = SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(admin_username='owner'),
                                               orders_client=SimpleNamespace(get_scoped_performance_ledger=native)))
    service = MonthlyPortfolio(None, app)
    service.fetch_all = AsyncMock(return_value=[{
        'config_key': service.key(MONTH, 'PAPER', 'scope'), 'config_value': scope_for().model_dump_json(),
    }, {'config_key': service.key(date(2099, 12, 1), 'PAPER', 'scope'), 'config_value': '{}'}])
    service.read = AsyncMock(return_value=None)
    service.read_options = AsyncMock(return_value=option_reports())
    service.publish = AsyncMock()

    await service.process()

    native.assert_awaited_once_with(as_of='2026-11-30T21:00:00+00:00')
    service.read_options.assert_awaited_once_with(MONTH, 'owner')
    args = service.publish.await_args.args
    assert args[:2] == (MONTH, 'PAPER')
    assert args[2]['incomplete_days'] == 3 and args[2]['known_net'] == Decimal(554)


@pytest.mark.asyncio
async def test_monthly_worker_preserves_fast_source_when_peer_times_out(monkeypatch):
    monkeypatch.setattr('src.server.portfolio_monthly.SOURCE_TIMEOUT_SECONDS', 0.01)
    blocked = asyncio.Event()

    async def slow_orders(**_kwargs):
        await blocked.wait()

    state = SimpleNamespace(settings=SimpleNamespace(admin_username='owner'),
                            orders_client=SimpleNamespace(get_scoped_performance_ledger=slow_orders))
    service = MonthlyPortfolio(None, SimpleNamespace(state=state))
    service.fetch_all = AsyncMock(return_value=[
        {'config_key': service.key(month, 'PAPER', 'scope'), 'config_value': scope_for().model_dump_json()}
        for month in (date(2026, 10, 1), MONTH)
    ])
    service.read = AsyncMock(return_value=None)
    service.read_options = AsyncMock(return_value=option_reports())
    service.publish = AsyncMock()

    await service.process(from_month=MONTH)

    service.read_options.assert_awaited_once_with(MONTH, 'owner')
    assert service.publish.await_count == 1
    report = service.publish.await_args.args[2]
    assert report['known_net'] == Decimal(554)
    assert report['average_net'] is None and len(report['unavailable_sources']) == 1


@pytest.mark.asyncio
async def test_monthly_worker_reacts_to_committed_source_hints_without_waiting_for_clock():
    hints, completed = asyncio.Queue(), asyncio.Queue()
    cursor = SimpleNamespace(wait=hints.get)
    service = MonthlyPortfolio(None, None, signals=SimpleNamespace(open=AsyncMock(return_value=cursor)))

    async def process(*, from_month):
        completed.put_nowait(from_month)

    service.process = process
    task = asyncio.create_task(service.run())
    try:
        assert await asyncio.wait_for(completed.get(), timeout=2) is None
        hints.put_nowait([('orders.portfolio.month', '2026-12-01'),
                          ('options.portfolio.month', '2026-11-01'),
                          ('orders.portfolio.month', '2026-09-01'),
                          ('orders.cash.native', '2026-01-01')])
        # Startup and the new cursor may each request durable replay once.
        while (earliest := await asyncio.wait_for(completed.get(), timeout=2)) is None:
            pass
        assert earliest == date(2026, 9, 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_ordinary_fee_revision_notifies_its_fill_month_after_storage():
    repo = OrderRepository(None)
    repo.signals = SimpleNamespace(notify=Mock())
    repo._get_fill_table_columns = AsyncMock(return_value={'commission', 'fill_time'})
    fill = OrderFillRecord(adapter_id='ib', adapter_execution_id='fixture-fill',
        adapter_metadata={'extensions': {'accounting': {'performanceVersion': VERSION}}},
        fill_time=datetime.fromisoformat('2026-12-01T00:30:00+00:00'))
    repo.get_fill_by_adapter_execution_id = AsyncMock(return_value=fill)

    async def committed(*_args):
        repo.signals.notify.assert_not_called()

    repo.execute = AsyncMock(side_effect=committed)
    assert await repo.update_fill_fields('ib', 'fixture-fill', commission='1') is fill
    repo.signals.notify.assert_called_once_with('orders.portfolio.month', '2026-11-01')


@pytest.mark.asyncio
async def test_monthly_worker_rechecks_if_initial_pass_crosses_the_eight_am_cutoff(monkeypatch):
    clock = iter((datetime.fromisoformat('2026-12-01T07:59:59-05:00'),
                  datetime.fromisoformat('2026-12-01T13:00:01+00:00')))

    class ReviewClock(datetime):
        @classmethod
        def now(cls, tz):
            return next(clock).astimezone(tz)

    async def stop_before_waiting(awaitable, *, timeout):
        awaitable.close()
        assert timeout == 0
        raise asyncio.CancelledError

    monkeypatch.setattr('src.server.portfolio_monthly.datetime', ReviewClock)
    monkeypatch.setattr('src.server.portfolio_monthly.asyncio.wait_for', stop_before_waiting)
    service = MonthlyPortfolio(None, None)
    service.process = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await service.run()
    service.process.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_seals_month_and_evidence_routes_remain_distinct(monkeypatch):
    monkeypatch.setattr('src.server.routes.portfolio.require_runtime_entitlement', lambda *a, **kw: None)
    app = FastAPI()
    app.include_router(router)
    app.state.settings = SimpleNamespace(admin_username='owner')
    service = app.state.monthly_portfolio = SimpleNamespace(
        key=lambda *args: args[-1], seal=AsyncMock(return_value=True), read=AsyncMock(return_value=None),
        save_evidence=AsyncMock(),
    )
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username='other', roles=('admin',))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://api') as client:
        path = f'/portfolio/monthly/{MONTH}'
        assert (await client.get(path + '/PAPER')).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username='owner', roles=('admin',))
        assert (await client.get(path + '/PAPER')).json()['status'] == 'SCOPE_REQUIRED'
        assert (await client.put(path + '/scope', json=json.loads(scope_for().model_dump_json()))).status_code == 200
        service.seal.return_value = False
        assert (await client.put(path + '/scope', json=json.loads(scope_for().model_dump_json()))).status_code == 409
        assert (await client.put(path + '/PAPER/evidence', json={})).status_code == 409
        service.read.return_value = scope_for().model_dump(mode='json')
        assert (await client.put(path + '/PAPER/evidence', json={})).json()['status'] == 'SAVED'
        invalid_mark = dict(price='130', as_of=datetime.fromisoformat('2026-11-25T20:59:59+00:00'), reference='early')
        invalid = monthly_evidence(DAYS, {DAYS[0]: {'stock:X': invalid_mark}})
        assert (await client.put(path + '/PAPER/evidence', json=invalid.model_dump(mode='json'))).status_code == 422


@pytest.mark.asyncio
async def test_monthly_route_reads_only_the_current_runner_account(monkeypatch):
    monkeypatch.setattr('src.server.routes.portfolio.require_runtime_entitlement', lambda *a, **kw: None)
    binding = {
        'schemaVersion': 'performance-account-scope.v1', 'adapterId': 'ib', 'account': 'ordinary-native-account',
        'brokerEnvironment': 'LIVE',
    }
    lookup = AsyncMock(return_value=(200, binding, {}))
    monkeypatch.setattr('src.server.routes.portfolio.broker_runner_request', lookup)
    app = FastAPI()
    app.include_router(router)
    app.state.settings = SimpleNamespace(admin_username='owner')
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username='owner', roles=('admin',))
    paper = scope_for()
    live = paper.model_copy(update={'environment': 'LIVE'})
    entries = {
        ('PAPER', 'scope'): paper.model_dump(mode='json'), ('PAPER', 'report'): {'revision': 1},
        ('LIVE', 'scope'): live.model_dump(mode='json'), ('LIVE', 'report'): {'revision': 2},
    }
    read = AsyncMock(side_effect=entries.get)
    app.state.monthly_portfolio = SimpleNamespace(key=lambda month, env, field: (env, field), read=read)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://api') as client:
        path = f'/portfolio/monthly/{MONTH}'
        assert (await client.get(path)).json() == {'status': 'READY', 'report': {'revision': 2}}
        assert lookup.await_args.args[1:] == ('GET', '/broker/account/performance-scope')
        assert not any(call.args[0][0] == 'PAPER' for call in read.await_args_list)

        binding.update(account='different-native-account')
        assert (await client.get(path)).json() == {'status': 'SCOPE_REQUIRED', 'report': None}
        binding.update(account='ordinary-native-account', adapterId='different-adapter')
        assert (await client.get(path)).json() == {'status': 'SCOPE_REQUIRED', 'report': None}

        binding.update(adapterId='ib')
        binding.pop('brokerEnvironment')
        assert (await client.get(path)).status_code == 409
        del entries[('LIVE', 'scope')]
        assert (await client.get(path)).json() == {'status': 'READY', 'report': {'revision': 1}}


@pytest.mark.asyncio
async def test_mariadb_monthly_report_preserves_prior_revisions_and_evidence():
    from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory

    dsn = os.environ.get('ATI_PORTFOLIO_TEST_DSN', '')
    if not dsn.endswith('/ati_portfolio_report_test'):
        pytest.skip('Set ATI_PORTFOLIO_TEST_DSN to the isolated monthly portfolio test database')
    engine = create_async_engine(DatabaseSettings(dsn=dsn))
    settings = SimpleNamespace(admin_username='portfolio-mariadb-test')
    service = MonthlyPortfolio(create_session_factory(engine), SimpleNamespace(state=SimpleNamespace(settings=settings)))
    committed = []

    async def checked_push(event, payload, *, username, require_authenticated):
        assert event == 'strategy_spec.reports' and payload == {'month': MONTH.isoformat(), 'reportType': 'portfolio-monthly'}
        assert username == settings.admin_username and require_authenticated
        row = await service.read(service.key(MONTH, 'PAPER', 'report'))
        committed.append(row['revision'] if row else None)

    service.app.state.websocket_hub = SimpleNamespace(broadcast_to_user=checked_push)
    try:
        await service.execute('''CREATE TABLE IF NOT EXISTS config (
            config_key VARCHAR(191) PRIMARY KEY, config_value LONGTEXT
        )''')
        await service.execute('DELETE FROM config WHERE config_key LIKE ?', (service.prefix() + '%',))
        scope = scope_for()
        assert await service.seal(MONTH, scope)
        assert await service.seal(MONTH, scope)
        other_version = scope.options[0].model_copy(update={'strategy_version': 'other-version'})
        assert not await service.seal(MONTH, scope.model_copy(update={'options': (other_version,)}))
        evidence = monthly_evidence(DAYS)
        await service.save_evidence(MONTH, 'PAPER', evidence)
        initial = monthly_report(MONTH, scope, evidence, ledger([]), option_reports())
        await service.publish(MONTH, 'PAPER', initial, '2026-12-01T13:15:00+00:00')
        old = await service.read(service.key(MONTH, 'PAPER', 'report'))
        assert old['revision'] == 1 and old['after_all_costs'] == '539'

        revised = evidence.model_copy(update={'operating_costs': {}})
        await service.save_evidence(MONTH, 'PAPER', revised)
        latest = monthly_report(MONTH, scope, revised, ledger([]), option_reports())
        await asyncio.gather(*(service.publish(MONTH, 'PAPER', latest, f'2026-12-02T13:{index}:00+00:00')
                               for index in ('15', '16', '17')))
        await service.publish(MONTH, 'PAPER', latest | {'unavailable_sources': ['network']}, '2026-12-03T13:15:00+00:00')
        report = await service.read(service.key(MONTH, 'PAPER', 'report'))
        assert report['revision'] == 2 and report['average_after_all_costs'] is None
        assert committed == [None, 1, 2]
        assert await service.read(service.key(MONTH, 'PAPER', 'revision.1')) == old
        assert await service.read(service.key(MONTH, 'PAPER', 'evidence.' + old['evidence_fingerprint'])) == (
            evidence.model_dump(mode='json')
        )
        settings.admin_username = 'different-test-owner'
        assert await service.read(service.key(MONTH, 'PAPER', 'report')) is None
    finally:
        await engine.dispose()
