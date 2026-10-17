from unittest.mock import AsyncMock

import pytest

from src.orders.performance_service import PerformanceService, active_manifest_provider
from tests.orders.performance_fixtures import FactsRepository, shared_close


def manifest(environment='PAPER', profile='ib'):
    return {'adapter_id': 'ib', 'profile_id': profile, 'environment': environment}


@pytest.mark.asyncio
@pytest.mark.parametrize('metadata,enabled', [
    (manifest(), True), (manifest('paper'), True), (manifest('LIVE'), False),
    (manifest('SIMULATED'), False), (manifest('unknown'), False),
    (manifest(profile='another'), False), ({}, False), (None, False),
    ({**manifest(), 'adapter_id': 'another'}, False),
])
async def test_only_verified_paper_profile_enables_matched_reporting(metadata, enabled):
    repository = FactsRepository()
    repository.performance_manifest_provider = AsyncMock(return_value=metadata)
    ledger = await PerformanceService(repository).ledger(matched_reporting=True)
    assert (getattr(ledger, 'reporting_policy', None) == 'paper_matched_only') is enabled
    assert repository.performance_manifest_provider.await_count == 2


@pytest.mark.asyncio
async def test_manifest_missing_failure_switch_and_freshness_remain_strict():
    repository = FactsRepository()
    service = PerformanceService(repository)
    assert getattr(await service.ledger(matched_reporting=True), 'reporting_policy', None) != 'paper_matched_only'
    repository.performance_manifest_provider = AsyncMock(side_effect=RuntimeError('unavailable'))
    assert getattr(await service.ledger(matched_reporting=True), 'reporting_policy', None) != 'paper_matched_only'
    repository.performance_manifest_provider = AsyncMock(side_effect=[manifest(), manifest('LIVE')])
    assert getattr(await service.ledger(matched_reporting=True), 'reporting_policy', None) != 'paper_matched_only'
    repository.performance_manifest_provider = AsyncMock(return_value=manifest())
    assert (await service.ledger(matched_reporting=True)).reporting_policy == 'paper_matched_only'
    repository.performance_manifest_provider.return_value = manifest('LIVE')
    assert getattr(await service.ledger(matched_reporting=True), 'reporting_policy', None) != 'paper_matched_only'


@pytest.mark.asyncio
async def test_unknown_account_other_adapter_cannot_inherit_paper_permission():
    rows = shared_close()
    rows[0]['account'] = ''
    rows[0]['fill_adapter_id'] = 'live'
    repository = FactsRepository(rows)
    repository.performance_manifest_provider = AsyncMock(return_value=manifest())
    assert getattr(await PerformanceService(repository).ledger(matched_reporting=True), 'reporting_policy', None) != 'paper_matched_only'


@pytest.mark.asyncio
async def test_provider_only_reads_manifest_and_closes_http_client():
    client = AsyncMock()
    client.get_manifest.return_value = manifest()
    provider = active_manifest_provider(lambda: client)
    assert await provider() == manifest()
    client.get_manifest.assert_awaited_once()
    client.close.assert_awaited_once()
    client.start.assert_not_called()
    client.connect.assert_not_called()


@pytest.mark.asyncio
async def test_manifest_timeout_falls_back_to_strict(monkeypatch):
    import asyncio
    import src.orders.performance_service as module
    monkeypatch.setattr(module, 'MANIFEST_TIMEOUT_SECONDS', 0.01)
    async def stalled():
        await asyncio.sleep(60)
    repository = FactsRepository()
    repository.performance_manifest_provider = stalled
    ledger = await asyncio.wait_for(PerformanceService(repository).ledger(matched_reporting=True), timeout=0.2)
    assert getattr(ledger, 'reporting_policy', None) != 'paper_matched_only'


async def paper_calendar(repository, **kwargs):
    from datetime import date
    from src.orders.performance_calendar import calendar_snapshot
    return await calendar_snapshot(repository, start=None, end=None,
                                   month_anchor=date(2026, 10, 1), matched_reporting=True, **kwargs)


def paper_repository(rows):
    repository = FactsRepository(rows)
    repository.performance_manifest_provider = AsyncMock(return_value=manifest())
    return repository


@pytest.mark.asyncio
async def test_paper_partial_and_empty_calendar_preserve_scope_and_nulls():
    rows = shared_close()
    partial = await paper_calendar(paper_repository([rows[0], rows[2]]))
    assert partial['quality']['status'] == 'PARTIAL'
    assert partial['stats']['netPnl'] == 197.5
    assert partial['reportingScope']['policy'] == 'paper_matched_only'
    assert partial['reportingScope']['hasMatchedTrades'] is True
    assert partial['reportingScope']['excludedExecutionCount'] == 1
    empty = await paper_calendar(paper_repository([rows[2]]))
    assert empty['quality']['status'] == 'EMPTY'
    assert empty['quality']['issues'] == []
    assert empty['stats']['netPnl'] is None
    assert empty['month_summary']['netPnl'] is None
    assert empty['reportingScope']['hasMatchedTrades'] is False
    assert empty['reportingScope']['excludedExecutionCount'] == 1


@pytest.mark.asyncio
async def test_paper_hard_error_blocks_and_live_orphan_is_strict():
    rows = shared_close()
    rows[0]['execution_commission'] = None
    result = await paper_calendar(paper_repository(rows))
    assert result['quality']['status'] == 'INCOMPLETE'
    assert result['stats']['netPnl'] is None
    live = FactsRepository([rows[-1]])
    live.performance_manifest_provider = AsyncMock(return_value=manifest('LIVE'))
    result = await paper_calendar(live)
    assert result['quality']['status'] == 'INCOMPLETE'
    assert result['stats']['netPnl'] is None
    assert not result.get('reportingScope')


@pytest.mark.asyncio
async def test_account_report_opts_in_but_raw_ledger_remains_strict():
    from datetime import date
    from types import SimpleNamespace
    from src.strategy_spec_service.reports_api import account_report
    from tests.orders.performance_fixtures import performance_client
    repository = paper_repository(shared_close())
    client = performance_client(repository)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        strategy_spec_repository=repository, orders_client=client)))
    try:
        result = await account_report(request, grain='day', anchor_date=date(2026, 10, 1))
        assert result['reportingScope']['policy'] == 'paper_matched_only'
        assert result['quality']['status'] == 'PARTIAL'
        assert float(result['metrics']['netRealizedPnl']) == 295
        assert result['reportingScope']['excludedExecutionCount'] == 1
        assert all(s['reportingScope']['policy'] == 'paper_matched_only' for s in result['strategies'])
        assert result['reconciliation']['reportingScope'] == result['reportingScope']
        strict = await client.get_performance_ledger()
        assert strict.reporting_policy is None
        assert float(strict.snapshot()['metrics']['netRealizedPnl']) == 294
        repository.rows = [shared_close()[-1]]
        result = await account_report(request, grain='day', anchor_date=date(2026, 10, 1))
        assert result['quality']['status'] == 'EMPTY'
        assert result['metrics']['netRealizedPnl'] is None
        assert result['reportingScope']['hasMatchedTrades'] is False
        strict = await client.get_performance_ledger()
        assert strict.snapshot()['quality']['status'] == 'INCOMPLETE'
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_overview_and_trade_details_opt_in_but_legacy_charts_remain_strict():
    from datetime import date
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.orders.routes.orders import (
        get_pnl_calendar_overview, _fetch_pnl_calendar_trades,
        _fetch_pnl_calendar_daily_chart,
    )
    rows = shared_close()
    repository = paper_repository([rows[0], rows[2]])
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(order_repository=repository)))
    overview = await get_pnl_calendar_overview(
        request, start=None, end=None, symbol=None, strategy=None, month_anchor=date(2026, 10, 1))
    assert overview['quality']['status'] == 'PARTIAL'
    details = await _fetch_pnl_calendar_trades(repository, trade_date=date(2026, 10, 1), symbol='AAPL')
    assert details['quality']['status'] == 'PARTIAL'
    assert details['reportingScope']['hasMatchedTrades'] is True
    assert len(details['trades']) == 1
    with pytest.raises(HTTPException) as exc:
        await _fetch_pnl_calendar_daily_chart(repository, start=None, end=None, month_anchor=date(2026, 10, 1))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize('quality,scope', [
    ({'status': 'PARTIAL', 'metricStatus': 'AVAILABLE'}, {'policy': 'paper_matched_only'}),
    ({'status': 'EMPTY', 'metricStatus': 'UNAVAILABLE'}, {'policy': 'paper_matched_only'}),
    ({'status': 'COMPLETE', 'metricStatus': 'AVAILABLE'}, {'policy': 'paper_matched_only'}),
    ({'status': 'INCOMPLETE', 'metricStatus': 'UNAVAILABLE'}, None),
])
async def test_share_source_rejects_unsupported_matched_scope(monkeypatch, quality, scope):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.server.routes import pnl_shares
    overview = {'quality': quality, 'reportingScope': scope, 'days': []}
    monkeypatch.setattr(pnl_shares, 'require_runtime_entitlement', lambda *a, **k: None)
    monkeypatch.setattr(pnl_shares, '_cloud', AsyncMock(return_value=SimpleNamespace(json=lambda: {})))
    monkeypatch.setattr(pnl_shares, '_account_equity', AsyncMock(return_value={}))
    monkeypatch.setattr(pnl_shares, '_get_orders_client', lambda request: SimpleNamespace(
        get_pnl_calendar_overview=AsyncMock(return_value=overview)))
    with pytest.raises(HTTPException) as exc:
        await pnl_shares.share_source(SimpleNamespace(), 'test-account', user=None)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_matched_scope_counts_follow_symbol_filter_and_hard_errors_clear_charts():
    from tests.orders.performance_fixtures import execution
    rows = shared_close()
    orphan = execution('orphan', 99, 'SELL', 1, 100, 'spec-deployment:9', 1,
                       position_effect='close', entry_order_links=[{'order_id': 999, 'quantity': 1}])
    orphan['symbol'] = 'MSFT'
    orphan['instrument_id'] = 'stk:MSFT'
    result = await paper_calendar(paper_repository(rows + [orphan]), symbol_filter='AAPL')
    assert result['stats']['netPnl'] == 295
    assert result['reportingScope']['excludedExecutionCount'] == 1
    assert all(item['fillId'] != 'orphan' for item in result['reportingScope']['exclusions'])
    rows[0]['execution_commission'] = None
    result = await paper_calendar(paper_repository(rows))
    assert result['quality']['status'] == 'INCOMPLETE'
    assert result['days'] == result['trades'] == result['weeklyMetrics'] == []
    assert result['charts']['dailyNet']['data'] == []
    assert result['charts']['dailyCumulative']['data'] == []
    assert all(value is None for value in result['stats'].values())


@pytest.mark.asyncio
async def test_unavailable_calendar_discards_numeric_daily_values_under_hard_error():
    from datetime import date
    from src.orders.performance_calendar import unavailable_calendar
    rows = shared_close()
    rows[0]['execution_commission'] = None
    snapshot = await PerformanceService(FactsRepository(rows)).query()
    snapshot['byDay'] = [{'date': '2026-10-01', 'netRealizedPnl': '999'}]
    assert snapshot['quality']['status'] == 'INCOMPLETE'
    result = unavailable_calendar(snapshot, month_anchor=date(2026, 10, 1))
    assert result['days'] == result['trades'] == result['weeklyMetrics'] == []
    assert all(value is None for value in result['stats'].values())
    assert all(value is None for value in result['month_summary'].values())
    def no_numbers(value):
        if isinstance(value, dict):
            return all(no_numbers(item) for item in value.values())
        return value == []
    assert no_numbers(result['charts'])



@pytest.mark.asyncio
@pytest.mark.parametrize('environment', ['LIVE', 'SIMULATED', 'unknown', None])
async def test_account_report_keeps_orphan_strict_without_verified_paper(environment):
    from datetime import date
    from types import SimpleNamespace
    from src.strategy_spec_service.reports_api import account_report
    from tests.orders.performance_fixtures import performance_client
    repository = paper_repository([shared_close()[-1]])
    repository.performance_manifest_provider = AsyncMock(return_value=manifest(environment) if environment else None)
    client = performance_client(repository)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        strategy_spec_repository=repository, orders_client=client)))
    try:
        result = await account_report(request, grain='day', anchor_date=date(2026, 10, 1))
        assert not result.get('reportingScope')
        assert result['quality']['status'] == 'INCOMPLETE'
        assert result['metrics']['netRealizedPnl'] is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_report_independent_metadata_and_ledger_reads_overlap():
    import asyncio
    from datetime import date
    from types import SimpleNamespace
    from src.strategy_spec_service.reports_api import account_report
    from ati_shared_sdk.common.accounting.performance import PerformanceLedger
    started = asyncio.Event()
    async def ledger(**kwargs):
        assert kwargs == {'matched_reporting': True}
        await asyncio.wait_for(started.wait(), 0.5)
        return PerformanceLedger([])
    async def packages():
        started.set()
        return []
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        strategy_spec_repository=SimpleNamespace(list_packages=packages),
        orders_client=SimpleNamespace(get_performance_ledger=ledger))))
    await account_report(request, grain='day', anchor_date=date(2026, 10, 1))
