"""Retained projections sort across pages; provisional fees never establish wins."""
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.performance import PerformanceQuery, metrics, performance_page
from src.options_service.repository import wire


def projection(identity, net, fees='FINAL'):
    return dict(round_id=identity, round_version=1, realized=True, net_pnl=net,
        fees_cash='2' if net is not None else None, fees_status=fees, gross_pnl=net,
        holding_minutes='10', overnight=False, manual_interventions=[],
        closed_ny_date='2026-10-13', template_pins=[dict(template_id=identity, version=1,kind='PRICING',content_hash='a'*64)])


def test_provisional_and_missing_fees_do_not_establish_winners_or_profit_factor():
    for value in (projection('estimated','5','PROVISIONAL'),projection('missing',None,'MISSING')):
        result=metrics([value])
        assert result['closed_rounds']==1 and result['known_net_rounds']==0
        assert result['winning_rounds'] is None and result['win_rate'] is None
        assert result['profit_factor'] is None and result['max_round_loss'] is None
        assert result['net_pnl']==value['net_pnl'], 'Retain the explicitly provisional cash estimate'
    result=metrics([projection('win','4'),projection('loss','-2'),projection('estimated','100','PROVISIONAL')])
    assert result['known_net_rounds']==2 and result['winning_rounds']==1
    assert result['win_rate']=='50' and result['profit_factor']=='2'
    assert result['net_pnl']=='102' and result['provisional_rounds']==1


class Session:
    def __init__(self, records): self.records=records
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    async def execute(self,*args): return N(mappings=lambda:N(all=lambda:self.records))


def repository(values):
    at=datetime(2026,10,18,tzinfo=timezone.utc)
    records=[dict(round_id=value['round_id'],resource_version=1,state='CLOSED',prepared=True,
        payload=wire(value),payload_hash=digest(value),revision=1,last_error=None,
        observed_at=at,source_as_of=at) for value in values]
    return N(sessions=lambda:Session(records),now=AsyncMock(return_value=at))


@pytest.mark.asyncio
async def test_full_aggregate_sort_precedes_pagination_and_binds_direction_to_cursor():
    repo=repository([projection('a','1'),projection('b','9'),projection('c','3'),projection('unknown',None,'MISSING')])
    query=PerformanceQuery(sort='net_pnl',direction='desc',limit=1)
    page=await performance_page(repo,'owner',query)
    assert page['items'][0]['template_id']=='b'
    second=await performance_page(repo,'owner',query.model_copy(update={'cursor':page['next_cursor']}))
    assert second['items'][0]['template_id']=='c'
    third=await performance_page(repo,'owner',query.model_copy(update={'cursor':second['next_cursor']}))
    assert third['items'][0]['template_id']=='a'
    last=await performance_page(repo,'owner',query.model_copy(update={'cursor':third['next_cursor']}))
    assert last['items'][0]['template_id']=='unknown' and last['next_cursor'] is None
    assert last['summary']==page['summary'], 'Pagination must not recalculate totals from one page'
    with pytest.raises(OptionDomainError,match='QUERY_CURSOR_INVALID'):
        await performance_page(repo,'owner',query.model_copy(update={'direction':'asc','cursor':page['next_cursor']}))
    with pytest.raises(OptionDomainError,match='QUERY_CURSOR_INVALID'):
        await performance_page(repo,'owner',query.model_copy(update={'sort':'fees_cash','cursor':page['next_cursor']}))
    asc=await performance_page(repo,'owner',PerformanceQuery(sort='net_pnl',direction='asc',limit=10))
    assert [item['template_id'] for item in asc['items']]==['a','c','b','unknown']
