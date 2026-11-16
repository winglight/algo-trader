from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.schemas import OrderIntent
from ati_shared_sdk.common.orders import OrderSource
from src.orders.service import OrderExecutionService
from src.orders.config import OrdersServiceSettings

@pytest.mark.asyncio
async def test_agent_intent_enters_original_order_path_without_system_strategy_entities():
 service=OrderExecutionService(None,OrdersServiceSettings())
 service._load_open_position=AsyncMock(return_value=None)
 service.submit_order=AsyncMock(return_value=object())
 intent=OrderIntent.model_validate(dict(intentId='agent-native-order',symbol='QQQ',side='buy',quantity=1,orderType='limit',limitPrice=1,ts='2026-11-16T00:00:00Z',source='agent',trace=dict(runId='actual-agent-run')))
 await service.submit_order_intent(intent)
 submission=service.submit_order.await_args.args[0]
 assert submission.order_source is OrderSource.AGENT
 assert submission.raw_payload['agent_task_run_id']=='actual-agent-run'
 assert all(getattr(submission,key) is None for key in ('strategy','strategy_name','workflow_id','spec_hash','package_id','deployment_id'))
 assert submission.command_id==intent.intent_id


@pytest.mark.asyncio
async def test_copilot_intent_uses_native_path_and_retains_conversation_context():
 service=OrderExecutionService(None,OrdersServiceSettings())
 service._load_open_position=AsyncMock(return_value=None)
 service.submit_order=AsyncMock(return_value=object())
 context=dict(turnId='synthetic-turn',question='Original chart question',contextHash='a'*64)
 intent=OrderIntent.model_validate(dict(intentId='synthetic-copilot-intent',symbol='QQQ',side='buy',quantity=2,orderType='market',
  ts='2026-11-16T00:00:00Z',source='copilot',trace=dict(strategyId='synthetic-copilot-plan',runId='synthetic-native-run'),
  metadata=dict(deploymentId=7,copilotContext=context)))
 await service.submit_order_intent(intent)
 submission=service.submit_order.await_args.args[0]
 assert submission.order_source is OrderSource.COPILOT
 assert submission.deployment_id==7 and submission.strategy=='synthetic-copilot-plan'
 assert submission.raw_payload['metadata']['copilotContext']==context
