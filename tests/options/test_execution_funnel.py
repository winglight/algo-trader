from copy import deepcopy
from datetime import datetime,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch
import pytest

from src.options_service.funnel import FunnelQuery,SaveFunnelScope,SubmitFunnelAnalysis,assemble_funnel,selected_algorithm,submit_analysis,quote_decomposition,pnl_facts
from decimal import Decimal
from ati_shared_sdk.common.options.canonical import utc_string
from src.options_service.auto_archive import financially_retired,last_valid_day,session_closed
from ati_shared_sdk.common.options.errors import OptionDomainError

DAY='2026-10-22'
NOW=datetime(2026,10,22,20,1,tzinfo=timezone.utc)
QUERY=FunnelQuery(trade_date=DAY)


def case():
    spec=dict(entry_policy=dict(trade_date=DAY,schedule=None),template_pins=[],legs=[])
    combos=[dict(selection_id=f's{i}',template_id=f'S0{i}',name=f'组合{i}',category='NORMAL_SCREENED',source_hash='a'*64) for i in range(1,6)]
    scope=dict(payload=dict(scope=dict(expected_templates=[f'S0{i}' for i in range(1,7)],combinations=combos,source_reference='Studio MCP test',source_complete=True)))
    baskets=[dict(basket_id=f'b{i}',status='ARCHIVED' if i==5 else 'READY',origin=dict(selection=dict(selection_id=f's{i}',content_hash='a'*64))) for i in range(2,6)]
    plans=[dict(basket_id=f'b{i}',spec=deepcopy(spec)) for i in range(3,6)]
    rounds=[dict(round_id=f'r{i}',basket_id=f'b{i}',state='CLOSED',reasons=[],resource_version=2,preparation={'retained':True},entry_request=dict(spec=deepcopy(spec))) for i in (4,5)]
    rounds[0]['reasons']=['QUOTE_STALE']
    projections={f'r{i}':dict(round_version=2,opened_at=DAY+'T14:00:00Z' if i==5 else None,fill_count=2 if i==5 else 0,realized=i==5,reconciliation_complete=True,
        closed_at=DAY+'T14:01:00Z' if i==5 else None,trade_legs=[],gross_pnl='-2' if i==5 else None,net_pnl='-2' if i==5 else None,fees_cash='0',fees_status='FINAL') for i in (4,5)}
    return scope,baskets,plans,rounds,projections,[]


def result(data=None):
    return assemble_funnel(QUERY,*(data or case()),as_of=utc_string(NOW))


def test_complete_funnel_distinguishes_templates_selections_and_retries():
    data=case();data[3].append(dict(data[3][0],round_id='retry',reasons=['QUOTE_STALE']))
    data[4]['retry']=deepcopy(data[4]['r4'])
    r=result(data)
    assert r['expected_template_count']==6 and r['generated_template_count']==5
    assert r['missing_templates']==['S06']
    assert r['generated_combinations']==5
    assert [x['count'] for x in r['stages']]==[4,3,2,1,1]
    assert r['attempts']==3
    assert [x['last_stage'] for x in r['items']]==['NOT_IMPORTED','PLAN_UNCONFIRMED','NOT_ENABLED','NO_OPENING_FILL','CLOSED']
    assert r['no_fill_blockers'][0]['combinations']==1
    assert r['categories'][0]['gross_pnl']=='-2'
    assert r['categories'][0]['net_pnl']=='-2'


def test_missing_studio_scope_is_unknown_not_zero_generated():
    data=list(case());data[0]=None
    r=result(data)
    assert r['expected_template_count'] is None and r['missing_templates'] is None
    assert r['generated_combinations'] is None and r['source_complete'] is False
    assert 'STUDIO_RESEARCH_SCOPE_INCOMPLETE' in r['evidence_gaps']


def test_final_cancellation_does_not_erase_prior_entry_refusals():
    data=case();data[3][0]['reasons']=['ENTRY_CANCELED_BEFORE_PREPARATION']
    data[3][0]['_analysis_reason_events']=[dict(sequence=3,at='2026-10-22T14:00:00Z',reason_codes=['ACCOUNT_SNAPSHOT_STALE'])]
    r=result(data)
    observation=r['items'][3]['rounds'][0]
    assert 'ACCOUNT_SNAPSHOT_STALE' in observation['reason_codes']
    assert observation['reason_history'][0]['sequence']==3
    assert any(x['code']=='ACCOUNT_SNAPSHOT_STALE' for x in r['no_fill_blockers'])


def test_stale_projection_never_establishes_fills_or_money():
    data=case();data[4]['r5']['round_version']=1
    r=result(data)
    assert r['stages'][-1]['count']==0 and r['stages'][-2]['count']==0
    assert r['categories'][0]['gross_pnl'] is None
    assert r['items'][-1]['evidence_gaps']==['FINANCIAL_PROJECTION_MISSING_OR_STALE']


def test_other_day_plan_does_not_establish_confirmation_for_this_session():
    data=case();data[2][0]['spec']['entry_policy']['trade_date']='2026-10-23'
    assert result(data)['items'][2]['last_stage']=='PLAN_UNCONFIRMED'


def test_live_plan_cannot_satisfy_paper_confirmation():
    data=case();data[2][0]['spec']['execution_target']={'environment':'LIVE'}
    assert result(data)['items'][2]['last_stage']=='PLAN_UNCONFIRMED'


def test_old_start_cannot_claim_latest_confirmed_version_was_enabled():
    data=case()
    data[2][-1].update(plan_id='new-plan',version=3)
    data[3][-1]['entry_request']['spec']['plan_version']=2
    r=result(data)
    assert r['items'][-1]['closed']
    assert r['items'][-1]['latest_plan_not_enabled']
    assert not r['items'][-1]['latest_plan_enabled']


def test_grant_counts_as_enabled_without_inventing_a_round_or_fill():
    data=list(case());data[5]=[dict(grant=dict(basket_id='b3',status='AVAILABLE'))]
    r=result(data)
    assert r['items'][2]['enabled'] and not r['items'][2]['opened']
    assert r['items'][2]['last_stage']=='NO_OPENING_FILL' and r['items'][2]['attempt_count']==0


def test_fees_unknown_and_causal_loss_judgement_remain_unknown():
    data=case();data[4]['r5'].update(net_pnl=None,fees_cash=None,fees_status='UNKNOWN')
    r=result(data)
    assert r['categories'][0]['gross_pnl']=='-2' and r['categories'][0]['net_pnl'] is None
    p=r['items'][-1]['pnl'][0]
    assert p['hypotheses']==[] and 'COUNTERFACTUAL_ENTRY_EXIT_REPLAY' in p['missing']


def test_packet_hash_stable_across_read_time_and_changes_on_financial_facts():
    a=result();b=assemble_funnel(QUERY,*case(),as_of='2026-10-23T00:00:00Z')
    assert a['packet_hash']==b['packet_hash']
    data=case();data[4]['r5']['gross_pnl']='-3'
    assert a['packet_hash']!=result(data)['packet_hash']


def test_native_early_close_ends_this_test_even_with_unfinished_combinations():
    data=case()
    data[3][-1]['preparation']={'protection':{'entry_authorization':{'risk_evidence':{'calendar':{
        'query':{'trade_date':DAY},'calendar':{'sessions':[{'session_close_at':DAY+'T17:00:00Z'}]},'reason_codes':[]}}}}}
    r=result(data)
    assert r['session']['status']=='ENDED_WITH_GAPS'
    assert r['session']['native_close_at']==DAY+'T17:00:00Z'
    assert r['session']['carry_unfinished_tests_to_next_day'] is False


def test_algorithm_identity_only_from_frozen_pins():
    assert selected_algorithm({'template_pins':[]})['custom']
    from ati_shared_sdk.common.options.plan_profiles import profile_pin
    value=selected_algorithm(dict(plan_profile='T09',template_pins=[profile_pin('T09')]))
    assert not value['custom'] and value['label']=='T09'


def test_quote_snapshot_comparison_is_accounting_not_a_causal_slippage_claim():
    d=quote_decomposition(dict(bid='1.34',ask='1.49'),dict(bid='1.12',ask='1.15'),1,100,1,Decimal('-37'))
    assert Decimal(d['snapshot_mid_move_cash'])+Decimal(d['fill_snapshot_residual_cash'])==Decimal('-37')
    assert d['snapshot_mid_move_cash']=='-28' and d['fill_snapshot_residual_cash']=='-9'
    assert 'not proven' in d['limitation']
    assert quote_decomposition(None,{},1,100,1,Decimal('-37')) is None


def test_entry_snapshot_stop_comparison_uses_original_shared_liquidation():
    from tests.options.test_workspace_estimate_freshness import setup
    _,_,snapshot,clock,spec,_=setup()
    frozen=spec.model_dump(mode='json')
    frozen['exit_policy']['initial_stop_value']='1'
    r=dict(round_id='round',state='CLOSED',reasons=[],entry_request=dict(spec=frozen,context=spec.execution_target.model_dump(mode='json')),
        preparation=dict(protection=dict(entry_authorization=dict(risk_evidence=dict(evaluated_at=utc_string(clock[0]),market=dict(feed='OPRA',quotes=[q.model_dump(mode='json') for q in snapshot.quotes]))))))
    result=pnl_facts(r,dict(projection_current=True,trade_legs=[]))
    assert result['entry_snapshot_comparison']['liquidation_reference']=='-0.1'
    assert result['entry_snapshot_comparison']['reference_not_above_initial_stop'] is True
    assert 'NOT_AN_EXIT_DECISION' in result['entry_snapshot_comparison']['basis']


def test_scope_rejects_duplicate_ids_and_unexpected_templates():
    scope=case()[0]['payload']['scope']
    body=dict(trade_date=DAY,environment='PAPER',**scope)
    assert len(SaveFunnelScope(**body).combinations)==5
    for update in [dict(expected_templates=['S01']),dict(combinations=[scope['combinations'][0]]*2)]:
        with pytest.raises(ValueError): SaveFunnelScope(**{**body,**update})


@pytest.mark.asyncio
async def test_external_analysis_rejects_stale_packets_and_foreign_references():
    payload=dict(trade_date=DAY,packet_hash='a'*64,hypotheses=[dict(dimension='STRATEGY',conclusion='Unknown without a market path.',evidence_refs=['foreign'],missing_evidence=['PATH'])])
    repo=N()
    with patch('src.options_service.funnel_review.funnel_period_page',AsyncMock(return_value=result())):
        with pytest.raises(OptionDomainError,match='FUNNEL_EVIDENCE_CHANGED'):
            await submit_analysis(repo,'owner',SubmitFunnelAnalysis(**payload),'key')
        payload['packet_hash']=result()['packet_hash']
        with pytest.raises(OptionDomainError,match='FUNNEL_EVIDENCE_INVALID'):
            await submit_analysis(repo,'owner',SubmitFunnelAnalysis(**payload),'key')


def test_expiry_prefers_last_schedule_day_and_earliest_economic_leg():
    current=dict(draft=dict(spec=dict(entry_policy=dict(trade_date=DAY,schedule=dict(valid_to='2026-10-25')),legs=[dict(contract=dict(expiry='2026-10-27')),dict(contract=dict(expiry='2026-10-24'))])))
    assert last_valid_day(current)=='2026-10-24'
    current['draft']['spec']['entry_policy']['schedule']=None
    assert last_valid_day(current)==DAY
    origin_only={'origin':{'selection':{'legs':[{'contract':{'expiry':'2026-10-27'}}]}}}
    assert last_valid_day(origin_only)=='2026-10-27'


def test_archive_uses_native_session_close_not_entry_buffer_or_midnight():
    native=dict(query=dict(trade_date=DAY),reason_codes=[],calendar=dict(sessions=[dict(canonical_id='c',session_close_at=DAY+'T17:00:00Z')]))
    assert session_closed(native,DAY,NOW,{'c'})==datetime(2026,10,22,17,tzinfo=timezone.utc)
    assert session_closed(native,DAY,NOW,{'other'}) is None
    assert session_closed(native,'2026-10-23',NOW,{'c'}) is None
    native['reason_codes']=['UNKNOWN']
    assert session_closed(native,DAY,NOW,{'c'}) is None


@pytest.mark.parametrize('change',[{'round':{'state':'PROTECTED'}},{'performance':{'quantities':{'c':1}}},{'performance':{'round_version':1}},{'performance':{'delivery_flat':False}},{'performance':None}])
def test_auto_archive_never_hides_exposure_or_unknown_reconciliation(change):
    record=dict(round=dict(state='CLOSED',preparation={'retained':True},resource_version=2),performance=dict(round_version=2,reconciliation_complete=True,delivery_flat=True,quantities={'c':0}))
    assert financially_retired([record])
    for k,v in change.items():
        if v is None:record[k]=None
        else:record[k].update(v)
    assert not financially_retired([record])


def test_never_prepared_canceled_round_has_no_financial_effect_to_hide():
    assert financially_retired([dict(round=dict(state='CANCELED',preparation=None),performance=None)])


def test_algorithm_selection_is_a_separate_funnel_with_historical_missing_branch():
    data=case();r=result(data)
    assert r['confirmed_without_algorithm']==3
    assert [x['count'] for x in r['algorithm_stages']]==[0,0,0,0,0]
    assert [x['count'] for x in r['stages']]==[4,3,2,1,1], 'Do not hide actual historical fills.'
    from ati_shared_sdk.common.options.plan_profiles import profile_pin
    for p in data[2]:p['spec'].update(plan_profile='T09',template_pins=[profile_pin('T09')])
    for record in data[3]:record['entry_request']['spec'].update(plan_profile='T09',template_pins=[profile_pin('T09')])
    r=result(data)
    assert r['confirmed_without_algorithm']==0
    assert [x['count'] for x in r['algorithm_stages']]==[3,3,2,1,1]
    assert r['algorithm_groups'][0]['algorithm']=='T09' and r['algorithm_groups'][0]['net_pnl']=='-2'


def test_one_completed_round_does_not_hide_another_open_position_in_the_same_combination():
    data=case();record=deepcopy(data[3][-1]);record['round_id']='still-open';data[3].append(record)
    projection=deepcopy(data[4]['r5']);projection.update(realized=False,closed_at=None);data[4]['still-open']=projection
    r=result(data);item=next(x for x in r['items'] if x['basket_id']=='b5')
    assert item['opened'] and not item['closed'] and item['last_stage']=='POSITION_NOT_CLOSED'


def test_missing_research_scope_keeps_display_identity_out_of_technical_ids():
    data=list(case())
    data[0]=None
    selection=data[1][0]['origin']['selection']
    selection.update(structure='LONG_CALL',legs=[dict(ratio=1,contract=dict(underlying='SPY',expiry='2026-11-20',strike='500',right='CALL'))])
    page=result(data)
    item=next(item for item in page['items'] if item['basket_id']==data[1][0]['basket_id'])
    assert item['name'] is None
    assert item['structure']=='LONG_CALL' and item['underlyings']==['SPY']
    assert item['leg_summary']==selection['legs']
    assert item['template_id']=='UNKNOWN'  # Missing research provenance stays unknown.
