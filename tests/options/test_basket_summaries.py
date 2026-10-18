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
    return {**dict(basket_id='owned',round_id=identity,entry_counted=False,trade_date=date(2026,10,18),active_basket_id=None,resource_version=1,payload=None,payload_hash=None,last_error=None),**updates}


def projection(identity='round',environment='PAPER',net='5'):
    return dict(round_id=identity,basket_id='owned',round_version=1,realized=True,execution_target={'environment':environment},net_pnl=net,gross_pnl='7',fees_cash='2',fees_status='PROVISIONAL',holding_minutes='10',overnight=False,manual_interventions=[])


def retained():
    return {'spec':{'plan_version':2,'entry_policy':{'mode':'DAILY_FIRST_APPROVED','daily_round_limit':2,'total_round_limit':5,'schedule':{'valid_from':'2026-10-18','valid_to':'2026-10-19','entry_start':'09:35','entry_end':'10:20'}},'exit_policy':{'overnight':'DENY'}}}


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
