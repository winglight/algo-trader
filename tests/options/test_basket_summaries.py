"""Portfolio cards use only retained owned facts, including unknowns."""
from datetime import date
from types import SimpleNamespace as N

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.basket_summaries import decorate_basket, load_basket_summaries
from src.options_service.repository import wire


def item():
    return dict(basket_id='owned',status='DRAFT',plan_version=None,execution_target={'environment':'PAPER'},leg_summary=[{'expiry':'2026-10-19'}])


def record(identity='round',**updates):
    frozen = dict(round_id=identity, basket_id='owned', state=updates.get('state', 'CLOSED'), reasons=[])
    return {**dict(round_payload=wire(frozen), round_hash=digest(frozen), basket_id='owned',round_id=identity,entry_counted=False,trade_date=date(2026,10,18),active_basket_id=None,state='CLOSED',resource_version=1,payload=None,payload_hash=None,last_error=None),**updates}


def projection(identity='round',environment='PAPER',net='5'):
    return dict(round_id=identity,basket_id='owned',round_version=1,realized=True,execution_target={'environment':environment},net_pnl=net,gross_pnl='7',fees_cash='2',fees_status='PROVISIONAL',holding_minutes='10',overnight=False,manual_interventions=[])


def retained():
    return {'spec':{'plan_version':2,'entry_policy':{'mode':'DAILY_FIRST_APPROVED','daily_round_limit':2,'total_round_limit':5,'schedule':{'valid_from':'2026-10-18','valid_to':'2026-10-19','entry_start':'09:35','entry_end':'10:20'}},'exit_policy':{'overnight':'DENY'}}}


def test_blocked_execution_is_not_lost_when_confirmed_basket_returns_ready():
    basket = {**item(), 'status': 'READY', 'plan_id': 'current'}
    frozen = dict(round_id='latest', basket_id='owned', state='BLOCKED', reasons=['FEE_ESTIMATE_UNAVAILABLE'])
    latest = record('latest', state='BLOCKED', plan_id='current', created_at='2026-10-18T14:01:00',
                    round_payload=wire(frozen), round_hash=digest(frozen))
    old = record('old', plan_id='current', created_at='2026-10-18T13:00:00')
    result = decorate_basket(basket, retained(), [latest, old], '2026-10-18T14:02:00Z')
    assert result['status'] == 'READY'  # Plan confirmation is not execution success.
    assert result['execution_summary']['state'] == 'BLOCKED'
    assert result['execution_summary']['reasons'] == ['FEE_ESTIMATE_UNAVAILABLE']
    assert result['execution_summary']['round_id'] == 'latest'
    assert decorate_basket({**basket, 'plan_id': 'new-plan'}, retained(), [latest], '2026-10-18T14:02:00Z')['execution_summary'] is None


def test_active_frozen_plan_wins_over_next_confirmed_plan():
    frozen = dict(round_id='active', basket_id='owned', state='PREPARING', reasons=['FEE_ESTIMATE_UNAVAILABLE'])
    active = record('active', state='PREPARING', plan_id='old-plan', active_basket_id='owned',
                    round_payload=wire(frozen), round_hash=digest(frozen))
    result = decorate_basket({**item(), 'status': 'RUNNING', 'plan_id': 'next'}, retained(), [active], '2026-10-18T14:02:00Z')
    assert result['execution_summary']['state'] == 'PREPARING'
    assert result['execution_summary']['reasons'] == ['FEE_ESTIMATE_UNAVAILABLE']
    active['round_hash'] = '0' * 64
    with pytest.raises(OptionDomainError):
        decorate_basket(item(), retained(), [active], '2026-10-18T14:02:00Z')


def test_missing_settings_and_observations_remain_explicitly_unknown():
    value=decorate_basket(item(),None,[],'2026-10-18T06:00:00Z')
    assert value['trading_summary']['source']=='UNCONFIGURED'
    assert value['trading_summary']['mode'] is None
    assert value['trading_summary']['valid_from'] is None
    assert value['trading_summary']['total_round_limit'] is None
    assert value['round_occupancy']['used']==0
    assert value['performance_summary']['net_pnl'] is None
    assert value['performance_summary']['unrealized_pnl'] is None
    assert value['performance_summary']['unrealized_reason']=='VISIBLE_WORKSPACE_OBSERVATION_REQUIRED'
    assert value['portfolio_stage']=='PREPARATION'


def test_policy_and_usage_are_retained_and_live_attempts_never_automatically_archive():
    facts=[record('used',entry_counted=True),record('reserved',active_basket_id='owned'),record('old',entry_counted=True,trade_date=date(2026,10,17))]
    value=decorate_basket(item(),retained(),facts,'2026-10-18T06:00:00Z')
    assert value['trading_summary']['valid_from']=='2026-10-18' and value['trading_summary']['entry_start']=='09:35'
    assert value['trading_summary']['mode']=='DAILY_FIRST_APPROVED'
    assert value['round_occupancy']==dict(used=2,reserved=1,daily_used=1,daily_reserved=1,trade_date='2026-10-18',as_of='2026-10-18T06:00:00Z')
    assert value['portfolio_stage']=='RUNNING'
    expired=item();expired['leg_summary']=[{'expiry':'2026-10-16'}]
    assert decorate_basket(expired,None,[],'2026-10-18T06:00:00Z')['portfolio_stage']=='HISTORICAL'
    assert decorate_basket(expired,None,[record('reserved',active_basket_id='owned')],'2026-10-18T06:00:00Z')['portfolio_stage']=='RUNNING'


def test_cash_summary_excludes_other_environment_and_old_version_and_checks_identity_hash():
    facts=[]
    for identity,environment,net in [('paper','PAPER','5'),('live','LIVE','99')]:
        value=projection(identity,environment,net)
        facts.append(record(identity,payload=wire(value),payload_hash=digest(value)))
    result=decorate_basket(item(),retained(),facts,'2026-10-18T06:00:00Z')['performance_summary']
    assert result['net_pnl']=='5' and result['closed_rounds']==1 and result['winning_rounds'] is None
    facts[0]['resource_version']=2
    result=decorate_basket(item(),retained(),facts,'2026-10-18T06:00:00Z')['performance_summary']
    assert result['net_pnl'] is None and result['pending_projection_rounds']==1
    facts[0]['payload_hash']='0'*64
    with pytest.raises(OptionDomainError):decorate_basket(item(),retained(),facts,'2026-10-18T06:00:00Z')
    wrong=projection();wrong['basket_id']='foreign'
    with pytest.raises(OptionDomainError,match='PERFORMANCE_SCOPE_INVALID'):
        decorate_basket(item(),retained(),[record(payload=wire(wrong),payload_hash=digest(wrong))],'2026-10-18T06:00:00Z')


@pytest.mark.asyncio
async def test_batch_read_is_scoped_to_owned_current_page_baskets_only():
    class Session:
        async def execute(self,sql,params):
            assert 'b.subject=:subject' in sql and 'IN (:basket_0,:basket_1)' in sql
            assert params=={'subject':'owner','basket_0':'first','basket_1':'second'}
            return N(mappings=lambda:N(all=lambda:[]))
    assert await load_basket_summaries(Session(),'owner',['first','second'])=={'first':[],'second':[]}
    assert await load_basket_summaries(None,'owner',[])=={}


@pytest.mark.parametrize('missing',[True,False])
def test_pending_closed_round_never_turns_partial_cash_into_cumulative_total(missing):
    known=projection('known');known['fees_status']='FINAL'
    good=record('known',payload=wire(known),payload_hash=digest(known))
    late=projection('late')
    waiting=record('late') if missing else record('late',resource_version=2,payload=wire(late),payload_hash=digest(late))
    summary=decorate_basket(item(),retained(),[good,waiting],'2026-10-18T06:00:00Z')['performance_summary']
    assert summary['closed_rounds']==1 and summary['pending_closed_rounds']==1
    assert summary['net_pnl'] is None and summary['fees_cash'] is None
    assert summary['summary_complete'] is False and summary['incomplete_reason']=='CLOSED_ROUND_PROJECTION_PENDING'


@pytest.mark.parametrize('other_environment',[False,True])
def test_pending_open_or_other_environment_does_not_pollute_known_realized_cash(other_environment):
    known=projection('known');known['fees_status']='FINAL'
    good=record('known',payload=wire(known),payload_hash=digest(known))
    frozen={'entry_request':{'context':{'environment':'LIVE' if other_environment else 'PAPER'}}}
    waiting=record('waiting',state='CLOSED' if other_environment else 'PREPARING',round_payload=wire(frozen),round_hash=digest(frozen))
    summary=decorate_basket(item(),retained(),[good,waiting],'2026-10-18T06:00:00Z')['performance_summary']
    assert summary['net_pnl']=='5' and summary['fees_cash']=='2'
    assert summary['pending_projection_rounds']==1 and summary['pending_closed_rounds']==0
    assert summary['summary_complete'] is True

