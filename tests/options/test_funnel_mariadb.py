"""Retained scope idempotency/ownership and automatic archival on real SQL."""
import asyncio,json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch
import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.options_service.repository import LocalOptionsRepository,wire,row
from src.options_service.funnel import SaveFunnelScope,FunnelQuery,save_scope,funnel_page
from src.options_service.auto_archive import ExpiredBasketArchiver
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark=pytest.mark.integration


def test_owned_scope_replay_archive_preserves_confirmed_history_and_other_owner():
    async def scenario():
        async with database() as (_,_,_,sessions):
            root=Path(__file__).resolve().parents[2]
            spec=OptionExecutionSpec.model_validate(json.loads((root/'tests/orders/fixtures/options-journal.json').read_text())['spec'])
            sql=(root/'data/algo_trader.sql').read_text().split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_BEGIN')[1].split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_END')[0]
            from uuid import uuid4
            owner='funnel-'+uuid4().hex;other=owner+'-other';bid=owner+'-basket';foreign=owner+'-foreign'
            repo=LocalOptionsRepository(sessions)
            origin=dict(selection=dict(selection_id=owner+'-selection',content_hash='a'*64,legs=[x.model_dump(mode='json') for x in spec.legs]))
            payload=dict(basket_id=bid,spec=spec.model_dump(mode='json'))
            request=SaveFunnelScope(trade_date='2026-10-05',expected_templates=['S01','S02'],combinations=[dict(selection_id=owner+'-selection',template_id='S01',name='MCP observation',category='NORMAL_SCREENED',source_hash='a'*64)],source_reference='Synthetic Studio MCP fixture',source_complete=True)
            async with sessions() as s:
                for statement in sql.split(';'):
                    if statement.strip():await s.execute(statement)
                for identity,subject in [(bid,owner),(foreign,other)]:
                    await s.execute("INSERT INTO option_local_basket(basket_id,subject,account_key,context,context_hash,status) VALUES(:id,:subject,:key,:context,:hash,'READY')",dict(id=identity,subject=subject,key='b'*64,context=wire(spec.execution_target.model_dump(mode='json')),hash=digest(spec.execution_target.model_dump(mode='json'))))
                await s.execute('INSERT INTO option_local_origin(source_key,basket_id,payload,payload_hash) VALUES(:key,:id,:payload,:hash)',dict(key='c'+digest(bid)[1:],id=bid,payload=wire(origin),hash=digest(origin)))
                await s.execute("INSERT INTO option_local_plan(plan_id,basket_id,version,payload,payload_hash) VALUES(:id,:basket,1,:payload,:hash)",dict(id=owner+'-plan',basket=bid,payload=wire(payload),hash=digest(payload)))
                await s.execute('UPDATE option_local_basket SET current_plan_id=:plan,plan_version=1 WHERE basket_id=:id',dict(plan=owner+'-plan',id=bid))
            # repo.read validates a complete PlanVersion: use a full saved plan.
            from ati_shared_sdk.common.options.contract import content_hash
            plan=dict(plan_id=owner+'-plan',basket_id=bid,version=1,spec=spec.model_dump(mode='json'),content_hash='0'*64,resource_version=1,status='CONFIRMED')
            plan['spec']['basket_id']=bid
            plan['content_hash']=content_hash('PlanVersion',plan)
            async with sessions() as s:
                await s.execute('UPDATE option_local_plan SET payload=:payload,payload_hash=:hash WHERE plan_id=:id',dict(payload=wire(plan),hash=digest(plan),id=owner+'-plan'))
            try:
                saved=await save_scope(repo,owner,request,'scope-command')
                assert await save_scope(repo,owner,request,'scope-command')==saved
                page=await funnel_page(repo,owner,FunnelQuery(trade_date='2026-10-05'))
                assert page['generated_combinations']==1 and page['stages'][0]['count']==1 and page['stages'][1]['count']==1
                assert page['missing_templates']==['S02']
                from src.options_service.funnel_review import FunnelPeriodQuery,funnel_period_page
                month=await funnel_period_page(repo,owner,FunnelPeriodQuery(trade_date='2026-10-22',period='MONTH',environment='PAPER'))
                assert month['from_date']=='2026-10-01' and month['to_date']=='2026-10-31'
                assert len(month['items'])==1 and month['decision_stages'][0]['templates']==1
                assert not (await funnel_page(repo,other,FunnelQuery(trade_date='2026-10-05')))['source_scope_recorded']
                # Native early close is factual evidence; does not assume16:00.
                calendar=dict(query=dict(trade_date='2026-10-05'),reason_codes=[],calendar=dict(sessions=[dict(canonical_id=x.contract.contract_id,session_close_at='2026-10-05T17:00:00Z') for x in spec.legs]))
                service=N(repository=repo,proposals=N(market=N(calendar=AsyncMock(return_value=N(model_dump=lambda **_:calendar)))))
                with patch('src.options_service.analysis_context.current_analysis_target',AsyncMock(return_value=spec.execution_target)),patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,N()))):
                    result=await ExpiredBasketArchiver(service).run_once(subject=owner)
                assert len(result['archived'])==1 and not result['pending']
                async with sessions() as s:
                    assert (await row(s,'SELECT status FROM option_local_basket WHERE basket_id=:id',dict(id=foreign)))['status']=='READY'
                    assert (await row(s,'SELECT COUNT(*) AS n FROM option_local_plan WHERE basket_id=:id',dict(id=bid)))['n']==1
                archived=await funnel_page(repo,owner,FunnelQuery(trade_date='2026-10-05'))
                assert archived['items'][0]['basket_status']=='ARCHIVED' and archived['stages'][1]['count']==1
                notifications=[]
                repo.events.signals=N(notify=lambda topic,key:notifications.append((topic,key)))
                async with sessions() as s:
                    await repo.events.append(s,subject=owner,aggregate_type='Performance',aggregate_id='round',aggregate_version=1,
                        target=None,event_type='performance.updated',command_id=None,payload=dict(basket_id=bid))
                    assert not notifications, 'Archival wakeup must follow the fact transaction commit.'
                assert ('options.trading',bid) in notifications
            finally:
                async with sessions() as s:
                    for table in ['option_local_operation','option_local_origin','option_local_plan','option_local_basket']:
                        await s.execute(f'DELETE FROM {table} WHERE basket_id IN (:a,:b)',dict(a=bid,b=foreign))
                    for subject in [owner,other]:
                        await s.execute('DELETE FROM option_local_analysis_snapshot WHERE subject=:subject',dict(subject=subject))
                        await s.execute('DELETE FROM option_local_event WHERE subject=:subject',dict(subject=subject))
                        await s.execute('DELETE FROM option_local_event_cursor WHERE subject=:subject',dict(subject=subject))
    asyncio.run(scenario())
