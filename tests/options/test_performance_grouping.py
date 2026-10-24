"""BUG353: strategies/baskets group actual rounds, never execution algorithms."""
import csv
import io
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.performance import PerformanceQuery, performance_page
from src.options_service.repository import wire


NOW = datetime(2026, 10, 23, 14, tzinfo=timezone.utc)
TARGET = dict(broker='IBKR', environment='PAPER', account_id='paper-test', profile_id='test')
LEGS = [dict(leg_id='call', ratio=1, contract=dict(underlying='SPY', expiry='2026-11-20',
    right='CALL', strike='500', contract_id='frozen-call', multiplier=100))]
PINS = [dict(template_id='T01', version=1, kind='PRICING', content_hash='a'*64),
    dict(template_id='local-release:T09', version=1, kind='EXIT', content_hash='b'*64)]


def record(round_id, basket_id='basket-a', *, structure='LONG_CALL', net='10',
        state='CLOSED', filled=True, pending=False, stale=False, origin=True, pins=None):
    pins = deepcopy(PINS if pins is None else pins)
    selection = dict(content_hash='c'*64, structure=structure, legs=deepcopy(LEGS))
    source = dict(subject='owner', selection=selection)
    frozen = dict(round_id=round_id, basket_id=basket_id, entry_request=dict(context=TARGET,
        spec=dict(basket_id=basket_id, selection_hash=selection['content_hash'], legs=deepcopy(LEGS),
            template_pins=pins)))
    value = dict(round_id=round_id, basket_id=basket_id, execution_target=TARGET, round_version=1,
        realized=state=='CLOSED' and filled, state=state, template_pins=pins,
        opened_at='2026-10-22T14:00:00Z' if filled else None,
        closed_ny_date='2026-10-22' if state=='CLOSED' and filled else None,
        net_pnl=net, gross_pnl=net, fees_cash='1', fees_status='FINAL', holding_minutes='61.25',
        overnight=False, manual_interventions=[], fill_count=2 if filled else 0)
    return dict(round_id=round_id, basket_id=basket_id, resource_version=2 if stale else 1,
        state=state, prepared=True, round_payload=wire(frozen), round_hash=digest(frozen),
        origin_payload=wire(source) if origin else None, origin_hash=digest(source) if origin else None,
        payload=None if pending else wire(value), payload_hash=None if pending else digest(value),
        revision=None if pending else 1, last_error=None, observed_at=NOW, source_as_of=NOW)


class Repository:
    def __init__(self, records):
        self.records, self.calls = records, []

    def sessions(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, sql, params):
        self.calls.append((sql, params))
        selected = deepcopy(self.records)
        # The main retained query keeps legacy SQL algorithm filters. The
        # dropdown query must not inherit them or the current page cursor.
        if 'pin' in params:
            pin = strict_json_loads(params['pin'])
            selected = [item for item in selected if any(all(value.get(k)==v for k,v in pin.items())
                for value in strict_json_loads(item['round_payload'])['entry_request']['spec']['template_pins'])]
        if 'basket_id' in params:
            selected = [item for item in selected if item['basket_id']==params['basket_id']]
        return SimpleNamespace(mappings=lambda:SimpleNamespace(all=lambda:selected))

    async def now(self, session):
        return NOW


async def page(records, **kwargs):
    repo = Repository(records)
    kwargs.setdefault('view', 'structures')
    kwargs.setdefault('executed_only', True)
    return await performance_page(repo, 'owner', PerformanceQuery(**kwargs)), repo


@pytest.mark.asyncio
async def test_multiple_algorithms_do_not_duplicate_structure_rounds_or_cash():
    result, repo = await page([record('r1'), record('r2', 'basket-b', net='-3')])
    assert len(result['items']) == 1
    group = result['items'][0]
    assert group['strategy_template_id']=='LONG_CALL' and group['strategy_template_name']=='买入看涨'
    assert group['closed_rounds']==2 and group['net_pnl']=='7'
    assert result['summary']['closed_rounds']==2 and result['summary']['net_pnl']=='7'
    assert len(repo.calls)==2
    assert all('b.subject=:subject' in sql and params['environment']=='PAPER' for sql,params in repo.calls)
    assert all('current_plan_id' not in sql and "b.status<>'ARCHIVED'" not in sql for sql,_ in repo.calls)


@pytest.mark.asyncio
async def test_baskets_group_by_identity_but_display_descriptive_names_without_ids():
    result, _ = await page([record('r1'),record('r2',net='5'),record('r3','basket-b',net='-2')],view='baskets')
    assert [(item['basket_id'],item['closed_rounds'],item['net_pnl']) for item in result['items']]==[
        ('basket-a',2,'15'),('basket-b',1,'-2')]
    names = [item['basket_name'] for item in result['items']]
    assert names[0]==names[1]  # Identical contracts may share a display name; grouping still uses basket identity.
    assert all('basket-' not in name for name in names)
    assert all('SPY' in name and '买入看涨' in name and '2026-11-20' in name and '500C' in name for name in names)


@pytest.mark.asyncio
async def test_algorithm_filter_is_independent_and_dropdowns_cover_other_retained_choices():
    result, repo = await page([record('r1'),record('r2','basket-b',structure='LONG_PUT',pins=[
        dict(template_id='T03',version=2,kind='PRICING',content_hash='d'*64)])],template_id='T01',limit=1)
    assert result['summary']['closed_rounds']==1 and result['items'][0]['net_pnl']=='10'
    assert {item['id'] for item in result['trading_algorithms']}=={'T01','local-release:T09','T03'}
    assert {item['id'] for item in result['strategy_templates']}=={'LONG_CALL','LONG_PUT'}
    assert 'pin' in repo.calls[0][1] and 'pin' not in repo.calls[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize('view',['structures','baskets'])
async def test_unfilled_and_missing_only_groups_hidden_without_falsifying_coverage(view):
    result, _ = await page([record('r1'),record('no-fill','basket-b',structure='LONG_PUT',filled=False),
        record('missing','basket-c',structure='IRON_CONDOR',pending=True)], view=view)
    assert len(result['items'])==1 and result['items'][0]['net_pnl']=='10'
    assert result['summary']['net_pnl'] is None and result['summary']['coverage']=='PARTIAL'
    assert result['summary']['closed_rounds']==1 and result['pending_projection_rounds']==1


@pytest.mark.asyncio
async def test_missing_same_structure_invalidates_visible_cash_not_unaffected_basket():
    records=[record('r1'),record('missing','basket-b',pending=True)]
    structures, _=await page(records)
    assert structures['items'][0]['net_pnl'] is None and structures['items'][0]['pending_closed_rounds']==1
    baskets, _=await page(records,view='baskets')
    assert baskets['items'][0]['net_pnl']=='10' and baskets['items'][0]['coverage']=='COMPLETE'


@pytest.mark.asyncio
async def test_stale_filled_round_retains_identity_without_stale_cash():
    result,_=await page([record('stale',stale=True)],view='baskets')
    assert result['items'][0]['basket_id']=='basket-a'
    assert result['items'][0]['net_pnl'] is None
    assert result['items'][0]['closed_rounds']==0 and result['items'][0]['coverage']=='PARTIAL'


@pytest.mark.asyncio
async def test_missing_origin_is_unknown_not_inferred_from_economic_legs():
    result,_=await page([record('r1',origin=False)],strategy_template_id='UNKNOWN')
    assert result['items'][0]['strategy_template_id']=='UNKNOWN'
    assert result['items'][0]['strategy_template_name']=='未知策略结构'
    assert result['summary']['net_pnl']=='10'


@pytest.mark.asyncio
async def test_structure_filter_scopes_pending_and_error_counts_and_round_drilldown():
    excluded=record('other','basket-b',structure='LONG_PUT',pending=True)
    excluded['last_error']='SOURCE_UNAVAILABLE'
    result,_=await page([record('r1'),excluded],strategy_template_id='LONG_CALL')
    assert result['summary']['net_pnl']=='10' and result['pending_projection_rounds']==0
    assert result['source_error_rounds']==0
    drill,_=await page([record('r1')],view='rounds',strategy_template_id='LONG_CALL',include_position_legs=True)
    assert drill['items'][0]['strategy_template_name']=='买入看涨'
    assert drill['items'][0]['position_legs']==LEGS


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['hash','subject','selection_hash','legs'])
async def test_corrupt_or_unrelated_origin_cannot_relabel_history(change):
    saved=record('r1')
    origin=strict_json_loads(saved['origin_payload'])
    if change=='hash':
        saved['origin_hash']='0'*64
    else:
        if change=='subject':
            origin['subject']='another-owner'
        if change=='selection_hash':
            origin['selection']['content_hash']='0'*64
        if change=='legs':
            origin['selection']['legs'][0]['contract']['strike']='600'
        saved.update(origin_payload=wire(origin),origin_hash=digest(origin))
    with pytest.raises(OptionDomainError):
        await page([saved])


@pytest.mark.asyncio
async def test_group_sort_and_pagination_apply_after_complete_aggregation_and_bind_filters():
    repo=Repository([record('a',structure='LONG_CALL',net='2'),
        record('b','basket-b',structure='LONG_PUT',net='9'),record('c','basket-c',structure='IRON_CONDOR',net='1')])
    query=PerformanceQuery(view='structures',executed_only=True,sort='net_pnl',direction='desc',limit=1)
    first=await performance_page(repo,'owner',query)
    assert first['items'][0]['strategy_template_id']=='LONG_PUT'
    second=await performance_page(repo,'owner',query.model_copy(update={'cursor':first['next_cursor']}))
    assert second['items'][0]['strategy_template_id']=='LONG_CALL'
    assert first['summary']==second['summary'] and first['summary']['net_pnl']=='12'
    with pytest.raises(OptionDomainError,match='QUERY_CURSOR_INVALID'):
        await performance_page(repo,'owner',query.model_copy(update={'cursor':first['next_cursor'],'view':'baskets'}))


@pytest.mark.asyncio
async def test_group_export_matches_grouping_and_preserves_unknown_cash():
    repo=Repository([record('r1'),record('missing','basket-b',pending=True)])
    result=await performance_page(repo,'owner',PerformanceQuery(view='structures',executed_only=True),export=True)
    rows=list(csv.DictReader(io.StringIO(result)))
    assert len(rows)==1 and rows[0]['strategy_template_name']=='买入看涨'
    assert rows[0]['closed_rounds']=='1' and rows[0]['net_pnl']=='' and rows[0]['coverage']=='PARTIAL'


@pytest.mark.asyncio
async def test_executed_only_legacy_templates_hide_pending_only_groups():
    result,_=await page([record('pending',pending=True)],view='templates')
    assert result['items']==[] and result['summary']['coverage']=='PARTIAL'


@pytest.mark.asyncio
async def test_open_filled_round_is_visible_but_not_reported_as_realized_zero():
    result,_=await page([record('open',state='OPEN')],view='baskets')
    assert len(result['items'])==1
    assert result['items'][0]['closed_rounds']==0 and result['items'][0]['net_pnl'] is None
    assert result['items'][0]['coverage']=='COMPLETE'


@pytest.mark.asyncio
async def test_unknown_strategy_filter_is_rejected_before_any_query():
    repo=Repository([])
    with pytest.raises(OptionDomainError,match='QUERY_STRATEGY_TEMPLATE_INVALID'):
        await performance_page(repo,'owner',PerformanceQuery(view='structures',strategy_template_id='T01'))
    assert repo.calls==[]


@pytest.mark.asyncio
async def test_partial_origin_and_wrong_projection_scope_are_rejected():
    saved=record('r1')
    saved['origin_payload']=None
    with pytest.raises(OptionDomainError,match='PERFORMANCE_ORIGIN_CHANGED'):
        await page([saved])
    saved=record('r1')
    value=strict_json_loads(saved['payload'])
    value['execution_target']={**TARGET,'account_id':'other'}
    saved.update(payload=wire(value),payload_hash=digest(value))
    with pytest.raises(OptionDomainError,match='PERFORMANCE_SCOPE_INVALID'):
        await page([saved])


@pytest.mark.asyncio
async def test_other_missing_group_does_not_disappear_from_export_coverage():
    repo=Repository([record('r1'),record('missing','basket-b',structure='LONG_PUT',pending=True)])
    result=await performance_page(repo,'owner',PerformanceQuery(view='baskets',executed_only=True),export=True)
    rows=list(csv.DictReader(io.StringIO(result)))
    assert len(rows)==1 and rows[0]['net_pnl']=='10' and rows[0]['coverage']=='COMPLETE'
    assert rows[0]['report_coverage']=='PARTIAL' and rows[0]['report_pending_closed_rounds']=='1'


@pytest.mark.asyncio
async def test_grouped_api_always_hides_unfilled_rounds_even_without_optional_flag():
    repo=Repository([record('no-fill',filled=False)])
    result=await performance_page(repo,'owner',PerformanceQuery(view='baskets'))
    assert result['items']==[] and result['summary']['closed_rounds']==0
    assert result['filters']['executed_only'] is True


@pytest.mark.asyncio
async def test_supported_structure_without_translated_label_retains_stable_identity(monkeypatch):
    from src.options_service.performance_groups import STRUCTURE_CODES, STRUCTURE_NAMES
    assert set(STRUCTURE_NAMES) - {'UNKNOWN'} == set(STRUCTURE_CODES)
    monkeypatch.delitem(STRUCTURE_NAMES, 'LONG_CALL')
    result, _ = await page([record('r1')], strategy_template_id='LONG_CALL')
    assert result['items'][0]['strategy_template_id'] == 'LONG_CALL'
    assert result['items'][0]['strategy_template_name'] == 'LONG_CALL'
