"""Real SQL locks/import/deployment recovery; native trading start is simulated."""
import asyncio
import time
import pytest
from fastapi import HTTPException
from src.copilot_service.chat import validate_answer
from src.copilot_service.repository import CopilotRepository
from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service.copilot_plans import ExecutePlan, execute_plan
from tests.mariadb_fixture import isolated_database
from tests.test_copilot_trade_plans import grounded


@pytest.mark.integration
def test_native_plan_concurrency_and_lost_receipt_recover_one_deployment():
    async def check():
        async with isolated_database() as db:
            repository = StrategySpecRepository(db.session_factory())
            await repository.ensure_compat_schema()
            chats = CopilotRepository(db.session_factory())
            await chats.ensure_schema()
            session = await chats.resolve('owner', {'domain':'chart','instrument':'QQQ','timeframe':'5m'})
            turn = await chats.begin('owner', session['id'], 'synthetic-plan', {'feature':'chat','text':'Original question'})
            await chats.claim('fixture-worker')
            answer, context = grounded()
            context['contextHash'] = 'a'*64
            context['parts'][0].update(kind='market.bars',source='synthetic')
            await chats.save_context(turn['id'], 'fixture-worker', context)
            result = validate_answer(answer, context)
            result.update(contextId=turn['id'],contextHash=context['contextHash'])
            await chats.finish(turn['id'], 'fixture-worker', result=result)
            service = StrategySpecService(repository=repository,require_bundle_signature=True,bundle_signature_secret='')
            payload = ExecutePlan(turnId=turn['id'],planId='long',quantity=1,targetIndex=0,expiresAt=time.time()+3600)
            identity = dict(owner='owner',binding={})
            entered, release = asyncio.Event(), asyncio.Event()
            starts = []
            async def synthetic_start(deployment_id):
                starts.append(deployment_id)
                await repository.update_deployment_status(deployment_id,status='running')
                entered.set()
                await release.wait()
            service.start_deployment = synthetic_start
            original_execute = repository.execute
            lose_receipt = True
            async def execute(sql, params=()):
                nonlocal lose_receipt
                if lose_receipt and "SET state='started'" in sql:
                    lose_receipt = False
                    raise RuntimeError('Synthetic receipt loss after native start')
                return await original_execute(sql, params)
            repository.execute = execute
            first = asyncio.create_task(execute_plan(service,payload,identity,'local-owner'))
            try:
                await asyncio.wait_for(entered.wait(),20)
                with pytest.raises(HTTPException) as collision:
                    await execute_plan(service,payload,identity,'local-owner')
                assert collision.value.detail['code']=='COPILOT_PLAN_IN_PROGRESS'
            finally:
                release.set()
            with pytest.raises(RuntimeError,match='Synthetic receipt loss'):
                await first
            receipt = await execute_plan(service,payload,identity,'local-owner')
            assert await execute_plan(service,payload,identity,'local-owner') == receipt
            assert starts == [receipt['deploymentId']]
            for table in ('strategy_packages','strategy_package_versions','strategy_deployments','strategy_copilot_plan_executions'):
                assert (await repository.fetch_one('SELECT COUNT(*) AS count FROM '+table))['count']==1
            assert receipt['stopLossPrice']=='98.25' and receipt['takeProfitPrice']=='104.875'
            assert receipt['context']['turnId']==turn['id']
            assert receipt['orderOutcome']=='not_observed'
    asyncio.run(check())
