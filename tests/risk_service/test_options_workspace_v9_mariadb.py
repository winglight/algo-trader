"""V9 controls through authenticated HTTP and real durable Risk storage.

Only the explicitly selected ati_options_test database is used. No broker calls.
"""
import asyncio
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import httpx
import pytest
from fastapi import FastAPI
from ati_shared_sdk.common.options.canonical import digest,utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget,OptionExecutionSpec,ProtectionSession,OptionExitPolicy
from ati_shared_sdk.common.options.protection import ProtectionDetails,ProtectionTighten,OptionProtectionClient,ProtectionCarryApproval
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import reconcile_account
from src.risk_service.options_protection import OptionProtectionRepository
from src.risk_service.options_overnight import inventory_hash,exit_hash
from src.risk_service.routes.options_protection import router
from tests.risk_service.test_exposure_repository_mariadb import database
from tests.account.test_options_repository_mariadb import evidence
ROOT=Path(__file__).resolve().parents[2]
pytestmark=pytest.mark.integration

@pytest.mark.parametrize('mode',['trailLeg','trailSpot'])
def test_active_rule_amendments_retain_checkpoints_and_one_night_approval(mode):
 async def scenario():
  async with database() as (exposure,scope,_,sessions):
   block=(ROOT/'data/algo_trader.sql').read_text().split('-- ATI_OPTIONS_V9_PROTECTION_BEGIN')[1].split('-- ATI_OPTIONS_V9_PROTECTION_END')[0]
   async with sessions() as session:
    for sql in block.split(';'):
     if sql.strip():await session.execute(sql)
   target=ExecutionTarget(**scope.model_dump(),profile_id='profile',expected_generation=7)
   raw=json.loads((ROOT/'tests/orders/fixtures/options-journal.json').read_text())['spec']
   raw['execution_target']=target.model_dump(mode='json');raw['basket_id']=scope.account_id
   for binding in raw['bindings']:binding.update(profile_id=target.profile_id,generation=7)
   refs=[dict(leg_id=leg['leg_id'],entry='3' if leg['ratio']>0 else '1.5',stop='2' if leg['ratio']>0 else '2.5',take_profit='4' if leg['ratio']>0 else '1') for leg in raw['legs']]
   raw['exit_policy'].update(overnight='REVIEW_DAILY',trailing_enabled=True,trailing_activation_profit='0',trailing_distance='0.3',rule=dict(mode=mode,leg_prices=refs,underlying_direction='UP' if mode=='trailSpot' else None,underlying_stop='595' if mode=='trailSpot' else None,keep_take_profit=False))
   spec=OptionExecutionSpec.model_validate(raw);repo=OptionProtectionRepository(exposure)
   now=datetime.now(timezone.utc)
   observed,owned,caps=evidence(target,now);reconciled=reconcile_account(observed,owned)
   account=AccountEvidenceSnapshot(**{**reconciled.model_dump(mode='json'),'capabilities':caps,'account_sequence':1,'recorded_at':utc_string(now),'checkpoint':digest(dict(evidence=reconciled.checkpoint,capabilities=caps.model_dump(mode='json'),account_sequence=1,blocking_reasons=reconciled.blocking_reasons))})
   identity='v9-'+scope.account_id
   state=ProtectionSession(protection_session_id=identity,round_id=scope.account_id,plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),execution_target=target,status='ARMED',actual_legs=[dict(leg_id=l.leg_id,signed_contracts=l.ratio*spec.groups) for l in spec.legs],effective_stop_value='1',highwater_value='1.6',guardian_owner='fixture',guardian_epoch=1,lease_expires_at=utc_string(now+timedelta(minutes=5)),active_close_group_id=None,orders_checkpoint='fixture-owned',account_checkpoint='fixture-account',resource_version=1)
   details=ProtectionDetails(session=state,spec=spec,reservation_id='test-reservation',health_reasons=[],active_close_intent_id=None,close_reason=None,requested_groups=None,account_evidence=account,leg_stops={refs[0]['leg_id']:'3.2',refs[1]['leg_id']:'1.4'} if mode=='trailLeg' else {},underlying_stop='599.7' if mode=='trailSpot' else None)
   async with sessions() as session:await repo._save(session,details,'FIXTURE',create=True)
   app=FastAPI();app.state.options_service_auth=OptionServiceAuth({'options':'o'*32});app.state.option_protection_repository=repo;app.add_exception_handler(OptionDomainError,option_error_response);app.include_router(router)
   try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://risk') as http:
     client=OptionProtectionClient('http://risk',service_token='o'*32,client=http)
     policy=spec.exit_policy.model_dump(mode='json');policy['initial_stop_value']='1.1';policy['trailing_distance']='0.2'
     if mode=='trailLeg':
      policy['rule']['leg_prices'][0]['stop']='3.3';policy['rule']['leg_prices'][1]['stop']='1.3'
     else:policy['rule']['underlying_stop']='599.8'
     cmd=ProtectionTighten(context=target,command_id='amend',expected_version=1,new_stop_value='1.1',reason='test tighter checkpoint',exit_policy=OptionExitPolicy.model_validate(policy))
     changed=await client.tighten(identity,cmd)
     assert await client.tighten(identity,cmd)==changed
     assert changed.exit_policy_override.trailing_distance=='0.2'
     restarted=OptionProtectionRepository(exposure);loaded=await restarted.get(identity,target)
     assert loaded==changed and loaded.spec==spec
     assert (loaded.leg_stops[refs[0]['leg_id']]=='3.3') if mode=='trailLeg' else loaded.underlying_stop=='599.8'
     wrong=deepcopy(policy);wrong['trailing_distance']='0.4'
     with pytest.raises(OptionDomainError,match='STOP_LOOSENING_FORBIDDEN'):
      await client.tighten(identity,ProtectionTighten(context=target,command_id='loosen',expected_version=loaded.session.resource_version,new_stop_value='1.1',reason='invalid',exit_policy=OptionExitPolicy.model_validate(wrong)))
     # A review is bound to inventory, exact exit revision and a short approval window.
     now=datetime.now(timezone.utc)
     report=dict(review_hash='a'*64,allowed=True,from_day='2026-10-05',next_day='2026-10-06',default_due_at='2026-10-05T19:45:00Z',approved_due_at='2026-10-06T19:45:00Z',expires_at=utc_string(now+timedelta(seconds=30)),inventory_hash=inventory_hash(loaded),exit_policy_hash=exit_hash(loaded))
     reviewed=await restarted.retain_overnight_review(loaded,report)
     command=ProtectionCarryApproval(context=target,command_id='carry',expected_version=reviewed.session.resource_version,review_hash=report['review_hash'])
     carried=await client.approve_overnight(identity,command)
     assert carried.effective_due_at==report['approved_due_at']
     assert await client.approve_overnight(identity,command)==carried
     revoked=await restarted.revoke_overnight(identity,target,'OVERNIGHT_STRESS_BUDGET_EXCEEDED')
     assert revoked.overnight_approval['revoked'] and revoked.effective_due_at==report['default_due_at']
     # A stale review cannot reinstate a revoked approval after policy changes.
     stale={**report,'expires_at':utc_string(now-timedelta(seconds=1))}
     await restarted.retain_overnight_review(revoked,stale)
     with pytest.raises(OptionDomainError,match='OVERNIGHT_REVIEW_CHANGED'):
      await client.approve_overnight(identity,ProtectionCarryApproval(context=target,command_id='stale-carry',expected_version=reviewed.session.resource_version,review_hash=report['review_hash']))
   finally:
    async with sessions() as session:
     for table in ('option_protection_command','option_protection_session'):
      await session.execute(f'DELETE FROM {table} WHERE account_key=:key',{'key':scope.key})
 asyncio.run(scenario())


def test_daily_grants_roll_over_without_reconfirming_and_late_days_are_skipped():
 from types import SimpleNamespace
 from src.options_service.repository import LocalOptionsRepository,wire
 from src.options_service.grants import DailyGrantRepository
 from ati_shared_sdk.common.options.models import PlanVersion
 from src.options_service.application import CreateBasket as CreateLocalBasket
 async def scenario():
  async with database() as (exposure,scope,clock,sessions):
   source=(ROOT/'data/algo_trader.sql').read_text()
   async with sessions() as session:
    for name in ('LOCAL_ORCHESTRATION','LOCAL_IMPORTS'):
     block=source.split('-- ATI_OPTIONS_V9_'+name+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+name+'_END')[0]
     block='\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--'))
     for sql in block.split(';'):
      if sql.strip():await session.execute(sql)
   target=ExecutionTarget(**scope.model_dump(),profile_id='profile',expected_generation=7)
   raw=json.loads((ROOT/'tests/orders/fixtures/options-journal.json').read_text())['spec']
   raw['execution_target']=target.model_dump(mode='json');raw['basket_id']=scope.account_id
   for b in raw['bindings']:b.update(profile_id='profile',generation=7)
   schedule=dict(timezone='America/New_York',valid_from='2026-10-05',valid_to='2026-10-09',entry_start='09:30',entry_end='10:30',monitor_minutes=45,day_stop_minutes=5,close_buffer_minutes=15,overnight_review_minutes=30,stress_spot_percent='2',stress_iv_points='5',stress_budget_cash='400')
   raw['entry_policy'].update(mode='DAILY_FIRST_APPROVED',total_round_limit=5,schedule=schedule,valid_from='2026-10-05T13:30:00Z',entry_deadline='2026-10-09T14:30:00Z')
   raw['exit_policy']['due_at']='2026-10-09T19:45:00Z';raw['confirmation']['confirmed_at']='2026-10-05T13:31:00Z'
   spec=OptionExecutionSpec.model_validate(raw)
   repo=LocalOptionsRepository(sessions)
   async def now(session):return clock[0]
   repo.now=now
   subject=scope.account_id
   try:
    await repo.create(CreateLocalBasket(basket_id=scope.account_id,execution_target=target),subject,'create')
    plan=PlanVersion(plan_id='plan-'+scope.account_id,basket_id=scope.account_id,version=1,spec=spec,content_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),resource_version=1,status='CONFIRMED')
    async with sessions() as session:
     await session.execute('INSERT INTO option_local_plan (plan_id,basket_id,version,payload,payload_hash) VALUES (:id,:basket,1,:payload,:hash)',dict(id=plan.plan_id,basket=scope.account_id,payload=wire(plan.model_dump(mode='json')),hash=digest(plan.model_dump(mode='json'))))
     await session.execute("UPDATE option_local_basket SET current_plan_id=:plan,plan_version=1,status='READY' WHERE basket_id=:basket",dict(plan=plan.plan_id,basket=scope.account_id))
    grants=DailyGrantRepository(repo)
    await grants.schedule_confirmed()
    async with sessions() as session:
     count=(await session.execute('SELECT COUNT(*) AS n FROM option_local_grant WHERE basket_id=:id',dict(id=scope.account_id))).mappings().one()['n']
     assert count==0 # Day-one 09:31 confirmation cannot auto-start a 09:30 window.
    clock[0]=datetime(2026,10,6,13,25,tzinfo=timezone.utc)
    await grants.schedule_confirmed();await grants.schedule_confirmed()
    async with sessions() as session:
     saved=(await session.execute('SELECT payload FROM option_local_grant WHERE basket_id=:id',dict(id=scope.account_id))).mappings().all()
     assert len(saved)==1
     grant=json.loads(saved[0]['payload'])['grant']
     assert grant['trade_date']=='2026-10-06' and grant['expires_at']=='2026-10-06T14:30:00Z'
     assert grant['plan_hash']==plan.content_hash
     # A carried holding consumes the next day's automatic opportunity.
     await session.execute("UPDATE option_local_basket SET status='RUNNING' WHERE basket_id=:id",dict(id=scope.account_id))
     await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,active_basket_id,payload,payload_hash) VALUES (:id,:id,'2026-10-06',1,:id,'{}',:hash)",dict(id=scope.account_id,hash=digest({})))
    clock[0]=datetime(2026,10,7,13,31,tzinfo=timezone.utc)
    await grants.schedule_confirmed()
    async with sessions() as session:
     day=(await session.execute("SELECT auto_claimed FROM option_local_day WHERE basket_id=:id AND trade_date='2026-10-07'",dict(id=scope.account_id))).mappings().one()
     assert day['auto_claimed']
     await session.execute('UPDATE option_local_round SET active_basket_id=NULL WHERE basket_id=:id',dict(id=scope.account_id))
     await session.execute("UPDATE option_local_basket SET status='READY' WHERE basket_id=:id",dict(id=scope.account_id))
    await grants.schedule_confirmed()
    async with sessions() as session:
     assert (await session.execute("SELECT COUNT(*) AS n FROM option_local_grant WHERE basket_id=:id AND trade_date='2026-10-07'",dict(id=scope.account_id))).mappings().one()['n']==0
    # Explicit manual monitoring may begin before open; its 45 minutes start
    # at 09:30, and no Risk preparation or order is requested at 09:25.
    from ati_shared_sdk.common.options.models import StartBasket
    from src.options_service.service import LocalOptionsService
    from unittest.mock import AsyncMock,patch
    clock[0]=datetime(2026,10,8,13,25,tzinfo=timezone.utc)
    async with sessions() as session:
     version=(await session.execute('SELECT resource_version FROM option_local_basket WHERE basket_id=:id',dict(id=scope.account_id))).mappings().one()['resource_version']
    started=await repo.start(scope.account_id,StartBasket(expected_version=version,plan_hash=plan.content_hash,
     trade_date='2026-10-08',execution_target=target),subject,'manual-before-open')
    pending=await repo.round(started['round_id'])
    assert pending['entry_request']['entry_expires_at']=='2026-10-08T14:15:00Z'
    risk=SimpleNamespace(prepare_outcome=AsyncMock())
    local=LocalOptionsService(repo,risk=risk,orders=None,guard=SimpleNamespace(guard=AsyncMock()))
    with patch('src.options_service.service.datetime') as wall:
     wall.now.return_value=clock[0]
     waiting=await local.advance(started['round_id'])
    assert waiting['state']=='PREPARING' and waiting['reasons']==['WAITING_ENTRY_WINDOW'] and not waiting['entry_counted']
    risk.prepare_outcome.assert_not_awaited()
   finally:
    async with sessions() as session:
     for table in ('option_local_grant','option_local_day','option_local_round','option_local_plan','option_local_operation'):
      await session.execute(f'DELETE FROM {table} WHERE basket_id=:id',dict(id=scope.account_id))
     for table in ('option_local_event','option_local_event_cursor'):
      await session.execute(f'DELETE FROM {table} WHERE subject=:id',dict(id=scope.account_id))
     await session.execute('DELETE FROM option_local_basket WHERE basket_id=:id',dict(id=scope.account_id))
 asyncio.run(scenario())
