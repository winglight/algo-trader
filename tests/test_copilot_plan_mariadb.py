"""Real SQL locks and order receipt recovery; no native trading is performed."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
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
def test_native_plan_concurrency_and_lost_receipt_recover_one_order_without_deployment():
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
            from ati_shared_sdk.common.orders_api import OrderRecordPayload
            order=OrderRecordPayload(id=10,adapter_id='fixture',symbol='QQQ',side='BUY',status='Submitted',quantity=1,filled_quantity=0)
            orders = []
            async def synthetic_submit(intent):
                orders.append(order)
                entered.set()
                await release.wait()
                return SimpleNamespace(order=order)
            service.create_deployment=AsyncMock();service.start_deployment=AsyncMock()
            service._orders_client=SimpleNamespace(list_orders=AsyncMock(side_effect=lambda _:SimpleNamespace(items=orders)),
                submit_order_intent=AsyncMock(side_effect=synthetic_submit),
                get_current_strategy_positions=AsyncMock(return_value={'schemaVersion':'strategy-positions.v1','positions':[{'ownerId':'placeholder'}]}))
            service._ensure_market_data_client=AsyncMock(return_value=SimpleNamespace(fetch_latest_price=AsyncMock(return_value=SimpleNamespace(price=101))))
            service._resolve_strategy_runtime_contract_identity=AsyncMock(return_value={'local_symbol':'QQQ'})
            service._risk_client=SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)))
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
            assert len(orders)==1 and 'deploymentId' not in receipt
            service.create_deployment.assert_not_awaited();service.start_deployment.assert_not_awaited()
            for table in ('strategy_packages','strategy_package_versions','strategy_deployments'):
                assert (await repository.fetch_one('SELECT COUNT(*) AS count FROM '+table))['count']==0
            assert (await repository.fetch_one('SELECT COUNT(*) AS count FROM strategy_copilot_plan_executions'))['count']==1
            assert receipt['stopLossPrice']=='98.25' and receipt['takeProfitPrice']=='104.875'
            assert receipt['context']['turnId']==turn['id']
            assert receipt['orderOutcome']=='Submitted'
            from src.strategy_spec_service.copilot_order_protection import active_records
            service._orders_client.get_current_strategy_positions.return_value['positions'][0]['ownerId']='copilot-plan:'+receipt['operationId']
            assert await active_records(service,'QQQ') == [receipt['orderProtection']]
    asyncio.run(check())
