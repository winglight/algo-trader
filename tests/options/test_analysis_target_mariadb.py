"""Economic baskets survive adapter changes; execution history stays immutable."""
import asyncio
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest,utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import ExecutionTarget,OptionExecutionSpec,PlanVersion
from src.options_service.application import CreateBasket
from src.options_service.repository import LocalOptionsRepository,wire,checked
from src.options_service.service import LocalOptionsService
from src.options_service.preferences import PlanPreferences,save_preferences
from src.options_service.queries import LocalQueries,ListOptions
from src.options_service.calendar_views import CalendarQuery,calendar_page
from src.options_service.performance import PerformanceQuery,performance_page
from src.options_service.round_queries import frozen_round_metadata
from src.options_service.research_views import _batch_summary
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark=pytest.mark.integration


def test_next_execution_plan_uses_current_adapter_without_rebinding_basket_or_history():
 async def scenario():
  async with database() as (_,scope,clock,sessions):
   root=Path(__file__).resolve().parents[2];sql=(root/'data/algo_trader.sql').read_text()
   async with sessions() as session:
    for name in ('LOCAL_ORCHESTRATION','LOCAL_IMPORTS'):
     block=sql.split('-- ATI_OPTIONS_V9_'+name+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+name+'_END')[0]
     for statement in '\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--')).split(';'):
      if statement.strip():await session.execute(statement)
   identity=scope.account_id;old=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='old-'+identity,profile_id='old-profile',expected_generation=9)
   fresh=ExecutionTarget(**scope.model_dump(),profile_id='current-plugin',expected_generation=1)
   repo=LocalOptionsRepository(sessions)
   repo.now=AsyncMock(side_effect=lambda session:clock[0])
   raw=json.loads((root/'tests/orders/fixtures/options-journal.json').read_text())['spec']
   raw.update(basket_id=identity,execution_target=old.model_dump(mode='json'))
   for binding in raw['bindings']:binding.update(broker=old.broker,environment=old.environment,profile_id=old.profile_id,generation=9)
   raw['confirmation']['confirmed_by']=identity
   refs=[dict(leg_id=leg['leg_id'],entry='3' if leg['ratio']>0 else '1.5',stop='2.75' if leg['ratio']>0 else '1.75',take_profit='3.1' if leg['ratio']>0 else '1.4') for leg in raw['legs']]
   raw['order_policy']['entry_signed_limit']='1.5';raw['exit_policy'].update(initial_stop_value='1',take_profit_value='1.7',rule=dict(mode='net',leg_prices=refs,underlying_direction=None,underlying_stop=None,keep_take_profit=True))
   spec=OptionExecutionSpec.model_validate(raw);plan=PlanVersion(plan_id='plan-'+identity,basket_id=identity,version=spec.plan_version,spec=spec,content_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),resource_version=1,status='CONFIRMED')
   async def resolve(target,request):
    assert target==fresh
    return N(results=[N(canonical_id=c.canonical_id,status='EXACT',contract=c,binding=N(canonical_id=c.canonical_id,broker_contract_id='current-native-'+str(i),local_symbol='current-local-'+str(i),exchange='CURRENT',adapter_id='current-plugin',adapter_version='1',qualified_at=utc_string(clock[0]))) for i,c in enumerate(request.contracts)])
   cap=N(adapter_id='current-plugin',adapter_version='1',observed_at=utc_string(clock[0]),expires_at=utc_string(clock[0]+timedelta(seconds=30)),shapes=[N(structure='LONG_CALL',max_legs=1,native_combo=False,capability=N(status='IMPLEMENTED'),net_tick='0.01')])
   market=N(resolve=AsyncMock(side_effect=resolve),capabilities=AsyncMock(return_value=cap))
   service=LocalOptionsService(repo,risk=None,orders=None,guard=N(current=AsyncMock(return_value=fresh),guard=AsyncMock()),market=market,feed='test-native')
   try:
    await repo.create(CreateBasket(basket_id=identity,execution_target=old),identity,'create')
    origin=dict(subject=identity,basket_id=identity,context=old.model_dump(mode='json'),selection=dict(content_hash=spec.selection_hash,legs=raw['legs']),bindings=[])
    async with sessions() as session:
     await session.execute('INSERT INTO option_local_origin (source_key,basket_id,payload,payload_hash) VALUES (:source,:id,:payload,:hash)',dict(source=digest(identity),id=identity,payload=wire(origin),hash=digest(origin)))
     await session.execute('INSERT INTO option_local_plan (plan_id,basket_id,version,payload,payload_hash) VALUES (:plan,:id,:version,:payload,:hash)',dict(plan=plan.plan_id,id=identity,version=spec.plan_version,payload=wire(plan.model_dump(mode='json')),hash=digest(plan.model_dump(mode='json'))))
     await session.execute("UPDATE option_local_basket SET current_plan_id=:plan,plan_version=:version,status='READY' WHERE basket_id=:id",dict(id=identity,plan=plan.plan_id,version=spec.plan_version))
    request=PlanPreferences(exit_profile="T09",expected_version=1,groups=spec.groups,entry_policy=spec.entry_policy,order_policy=spec.order_policy,risk_policy=spec.risk_policy,exit_policy=spec.exit_policy,price_inputs=[dict(leg_id=ref['leg_id'],selected_source='MANUAL',manual_price=ref['entry'],override_reason='Explicit new-account test reference') for ref in refs],adverse_buffer='0.03',total_fee_bound_cash='4')
    result=await save_preferences(service,identity,request,identity,'preferences')
    assert result['spec']['execution_target']==fresh.model_dump(mode='json') and result['spec']['plan_version']==spec.plan_version+1
    assert [b['provider_contract_id'] for b in result['spec']['bindings']]==['current-native-0','current-native-1']
    current=await repo.read(identity,identity)
    assert current['execution_target']==fresh.model_dump(mode='json')
    assert current['plan']==plan.model_dump(mode='json') and current['origin']==origin
    assert current['start_request']['execution_target']==old.model_dump(mode='json'),'An old confirmed plan must never receive the new account in its start payload'
    view=await service.read(identity,identity)
    assert view['execution_context_changed'] and view['analysis_execution_target']==fresh.model_dump(mode='json')
    queries=LocalQueries(repo)
    assert (await queries.list(identity,ListOptions(broker=fresh.broker)))['items'][0]['execution_target']==fresh.model_dump(mode='json')
    assert (await queries.list(identity,ListOptions(broker=old.broker)))['items']==[]
    round_id=identity+'-round'
    frozen=dict(round_id=round_id,basket_id=identity,state='CLOSED',reasons=[],entry_request=dict(context=fresh.model_dump(mode='json'),spec=result['spec']))
    async with sessions() as session:
     await session.execute('INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,active_basket_id,state,payload,payload_hash) VALUES (:round,:id,:day,1,:id,\'CLOSED\',:payload,:hash)',dict(round=round_id,id=identity,day=spec.entry_policy.trade_date,payload=wire(frozen),hash=digest(frozen)))
    projected=(await queries.list(identity,ListOptions(broker=fresh.broker),rounds=True))['items']
    assert len(projected)==1 and projected[0]['execution_target']==fresh.model_dump(mode='json')
    assert (await queries.list(identity,ListOptions(broker=old.broker),rounds=True))['items']==[]
    assert all(item['execution_target']==fresh.model_dump(mode='json') for item in (await calendar_page(repo,identity,CalendarQuery(broker=fresh.broker)))['items'])
    assert (await calendar_page(repo,identity,CalendarQuery(broker=old.broker)))['items']==[]
    async with sessions() as session:
     await session.execute('INSERT INTO option_local_performance (round_id,basket_id,payload,payload_hash,observed_at,source_as_of) VALUES (:round,:id,:payload,:hash,:now,:now)',dict(round=round_id,id=identity,payload=wire(dict(round_version=1,execution_target=fresh.model_dump(mode='json'),realized=False,template_pins=[])),hash=digest(dict(round_version=1,execution_target=fresh.model_dump(mode='json'),realized=False,template_pins=[])),now=clock[0].replace(tzinfo=None)))
    assert (await performance_page(repo,identity,PerformanceQuery(broker=old.broker,view='rounds')))['items']==[]
    assert len((await performance_page(repo,identity,PerformanceQuery(broker=fresh.broker,view='rounds')))['items'])==1
    metadata=await frozen_round_metadata(repo,await repo.round(round_id,identity),N(context=fresh,spec=OptionExecutionSpec.model_validate(result['spec'])))
    assert metadata['trade_date']==spec.entry_policy.trade_date
    summary_record=dict(batch_id='batch',round_id=round_id,revision=1,consent_revision=1,state='PENDING',last_error=None,basket_id=identity,plan_id=None,plan_version=2,underlying='SPY',round_payload=wire(frozen),round_hash=digest(frozen),template_pins=None,created_at=clock[0].replace(tzinfo=None),next_attempt_at=clock[0].replace(tzinfo=None))
    assert _batch_summary(summary_record)['execution_target']==fresh.model_dump(mode='json')
    async with sessions() as session:
     basket=(await session.execute('SELECT context,context_hash,account_key FROM option_local_basket WHERE basket_id=:id',dict(id=identity))).mappings().one()
     assert checked(basket['context'],basket['context_hash'])==old.model_dump(mode='json') and basket['account_key']==account_key(old),'No background rebinding of legacy basket metadata'
   finally:
    async with sessions() as session:
     for table in ('option_local_performance','option_local_round','option_local_draft','option_local_origin','option_local_operation','option_local_plan'):
      if table=='option_local_plan':await session.execute('UPDATE option_local_basket SET current_plan_id=NULL WHERE basket_id=:id',dict(id=identity))
      await session.execute(f'DELETE FROM {table} WHERE basket_id=:id',dict(id=identity))
     await session.execute('DELETE FROM option_local_basket WHERE basket_id=:id',dict(id=identity))
     for table in ('option_local_event','option_local_event_cursor'):await session.execute(f'DELETE FROM {table} WHERE subject=:id',dict(id=identity))
 asyncio.run(scenario())
