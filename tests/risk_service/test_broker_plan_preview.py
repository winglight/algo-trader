import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.options import BrokerOptionBinding,OptionContract,OptionContractKey,QualificationBatch,QualificationResult,OrderPreview
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.broker_plan_preview import preview_plan


@pytest.mark.asyncio
async def test_native_preview_never_activates_reserves_or_sends_an_order():
    raw=json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    spec=OptionExecutionSpec.model_validate(raw);results=[]
    for leg,b in zip(spec.legs,spec.bindings):
        contract=OptionContract(leg.contract.contract_id,OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})),None,None,None,'ACTIVE')
        binding=BrokerOptionBinding('ibkr_paper','0.4.0rc1','paper',spec.execution_target.account_id,leg.contract.contract_id,
            b.provider_contract_id,b.local_symbol,b.exchange,b.qualified_at,'native-version')
        results.append(QualificationResult(leg.contract.contract_id,'EXACT',binding,contract,()))
    runner=N(guard_option_context=AsyncMock(),qualify_option_contracts=AsyncMock(return_value=QualificationBatch(tuple(results),'2026-10-20T13:00:00Z')),
        option_capabilities=AsyncMock(return_value=N(revision='current')),
        preview_option_order=AsyncMock(return_value=OrderPreview('BROKER_WHAT_IF','500','2','USD',(),'2026-10-20T13:00:00Z')),
        submit_option_order=AsyncMock(),admission_fence=AsyncMock())
    guardian=N(admission_activation=N(runner=runner,activate=AsyncMock()),require_new_entry=AsyncMock(),repository=N(reserve=AsyncMock()),
        market=N(resolve=runner.qualify_option_contracts,capabilities=runner.option_capabilities))
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,command_id='preview-only',round_id='preview-only',order_group_id='preview-only',intent_id='preview-only',assessment_phase='PLAN_REVIEW')
    result=await preview_plan(N(guardian=guardian),request)
    assert result['execution_authority'] is False and result['preview']['required_buying_power_cash']=='500'
    runner.submit_option_order.assert_not_awaited()
    assert runner.admission_fence.await_count==2 and all(c.kwargs==dict(enforce=False) for c in runner.admission_fence.await_args_list)
    guardian.admission_activation.activate.assert_not_awaited();guardian.repository.reserve.assert_not_awaited()
    native=runner.preview_option_order.await_args.args[0]
    assert native.authorization_ref=='BROKER_PREVIEW_NO_EXECUTION_AUTHORITY'
    live=spec.model_copy(update={'execution_target':spec.execution_target.model_copy(update={'environment':'LIVE'})})
    with pytest.raises(OptionDomainError,match='BROKER_PREVIEW_SCOPE_DENIED'):
        await preview_plan(N(guardian=guardian),N(context=live.execution_target,spec=live))
