"""Partial retained cash must not masquerade as complete realized performance."""
import csv
import io
from datetime import date, datetime, timezone

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.performance import PerformanceQuery, performance_page
from src.options_service.repository import wire
from tests.options.test_performance_sorting import projection, repository


def pending_record(*, state='CLOSED', stale=False, template='known'):
    frozen=dict(round_id='pending',entry_request=dict(context={'environment':'PAPER'},
        spec={'template_pins':projection(template,'0')['template_pins']}))
    old=projection('pending','999') if stale else None
    return dict(round_id='pending',resource_version=2,state=state,prepared=True,
        round_payload=wire(frozen),round_hash=digest(frozen),payload=wire(old) if old else None,
        payload_hash=digest(old) if old else None,revision=1 if old else None,last_error=None,
        observed_at=datetime(2026,10,18,tzinfo=timezone.utc),source_as_of=datetime(2026,10,18,tzinfo=timezone.utc))


@pytest.mark.asyncio
@pytest.mark.parametrize('stale',[False,True])
async def test_known_cash_plus_missing_or_stale_closed_round_is_incomplete(stale):
    repo=repository([projection('known','5'),projection('unaffected','3')])
    repo.sessions().records.append(pending_record(stale=stale))
    page=await performance_page(repo,'owner',PerformanceQuery())
    assert page['pending_projection_rounds']==1
    assert page['summary']['closed_rounds']==2, 'Count only currently projected completed samples'
    assert page['summary']['pending_closed_rounds']==1
    assert page['summary']['summary_complete'] is False
    for field in ('net_pnl','gross_pnl','fees_cash','average_net','winning_rounds','win_rate','profit_factor','max_round_loss'):
        assert page['summary'][field] is None, field
    groups={item['template_id']:item for item in page['items']}
    assert groups['known']['coverage']=='PARTIAL' and groups['known']['net_pnl'] is None
    assert groups['unaffected']['coverage']=='COMPLETE' and groups['unaffected']['net_pnl']=='3'
    daily=await performance_page(repo,'owner',PerformanceQuery(view='days'))
    assert daily['items'][0]['net_pnl'] is None, 'Unknown close date cannot be assigned from trade date'
    exported_days=list(csv.DictReader(io.StringIO(await performance_page(repo,'owner',PerformanceQuery(view='days'),export=True))))
    assert exported_days[0]['net_pnl']=='' and exported_days[0]['coverage']=='PARTIAL'
    exported_rounds=list(csv.DictReader(io.StringIO(await performance_page(repo,'owner',PerformanceQuery(view='rounds'),export=True))))
    assert exported_rounds[0]['report_coverage']=='PARTIAL' and exported_rounds[0]['pending_closed_rounds']=='1'
    if stale:
        rounds=await performance_page(repo,'owner',PerformanceQuery(view='rounds'))
        pending=next(item for item in rounds['items'] if item['round_id']=='pending')
        assert pending['projection_current'] is False
        for field in ('entry_cashflow','exit_cashflow','fees_cash','gross_pnl','net_pnl'):
            assert pending[field] is None
        report=list(csv.DictReader(io.StringIO(await performance_page(repo,'owner',PerformanceQuery(view='rounds'),export=True))))
        assert next(item for item in report if item['round_id']=='pending')['net_pnl']==''


@pytest.mark.asyncio
async def test_pending_open_attempt_does_not_erase_known_realized_total():
    repo=repository([projection('known','5')])
    repo.sessions().records.append(pending_record(state='OPEN'))
    page=await performance_page(repo,'owner',PerformanceQuery())
    assert page['pending_projection_rounds']==1
    assert page['summary']['pending_closed_rounds']==0
    assert page['summary']['summary_complete'] is True
    assert page['summary']['net_pnl']=='5' and page['summary']['winning_rounds']==1


@pytest.mark.asyncio
async def test_stale_close_date_is_unknown_coverage_not_a_fictitious_in_range_round():
    current=projection('known','5');current['closed_ny_date']='2026-10-14'
    repo=repository([current]);repo.sessions().records.append(pending_record(stale=True))
    page=await performance_page(repo,'owner',PerformanceQuery(view='rounds',from_date=date(2026,10,14),to_date=date(2026,10,14)))
    assert [item['round_id'] for item in page['items']]==['known']
    assert page['summary']['pending_closed_rounds']==1 and page['summary']['net_pnl'] is None


@pytest.mark.asyncio
async def test_pending_round_hash_scope_is_checked_and_projection_change_invalidates_cursor():
    repo=repository([projection('a','5'),projection('b','3')])
    first=await performance_page(repo,'owner',PerformanceQuery(limit=1))
    repo.sessions().records[0]['revision']=2
    with pytest.raises(OptionDomainError,match='PERFORMANCE_PAGE_CHANGED'):
        await performance_page(repo,'owner',PerformanceQuery(limit=1,cursor=first['next_cursor']))
    pending=pending_record();pending['round_hash']='0'*64;repo.sessions().records.append(pending)
    with pytest.raises(OptionDomainError,match='LOCAL_STATE_CONFLICT'):
        await performance_page(repo,'owner',PerformanceQuery())
