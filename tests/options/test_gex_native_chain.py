"""Native catalog pagination and qualification before real GEX calculation."""
from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (
    BrokerOptionBinding, ContractPage, OptionContract, OptionContractKey,
    OptionContractQuery, OptionMarketSnapshot, OptionQuote, QualificationBatch,
    QualificationResult, option_contract_id,
)
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_reads import market_scope
from src.options_service import algorithm_pricing as module
from tests.options.test_workspace_estimate_proof import saved

AT='2026-10-05T14:00:00Z'


def contract(strike):
    key=OptionContractKey('SPY','2026-10-09','C',str(strike),'USD',100,'AMERICAN','PHYSICAL','STANDARD_100_SHARES')
    return OptionContract(option_contract_id(key),key,None,None,None,'ACTIVE')


def query(target):
    return OptionContractQuery(**dataclass_to_payload(market_scope(target)),underlying='SPY',
        expiry_from='2026-10-09',expiry_to='2026-10-09',right=None,
        strike_min='590',strike_max='610',cursor=None,limit=10)


@pytest.mark.asyncio
async def test_native_chain_collects_every_page_before_exact_qualification_and_honest_missing_data():
    draft=saved();target=draft.spec.execution_target
    contracts=(contract(599),contract(600))
    bindings=tuple(BrokerOptionBinding('ibkr_paper','fixture','paper',target.account_id,c.canonical_id,
        str(i+1),'SPY','SMART',AT,'fixture') for i,c in enumerate(contracts))
    quotes=tuple(OptionQuote(c.canonical_id,'1','2',1,1,AT,AT,'fixture','IBKR_LIVE','RESEARCH_ONLY','fixture',
        None,None,None,None,None,None,None,None,None) for c in contracts)
    market=N(underlying_snapshot=AsyncMock(return_value=N(underlying='SPY',bid='599',ask='601',observed_at=AT,as_of=AT)),
        contracts=AsyncMock(side_effect=[ContractPage((contracts[0],),'opaque-1',False,AT),
            ContractPage((),'opaque-2',False,AT),ContractPage((contracts[1],),None,True,AT)]),
        resolve=AsyncMock(return_value=QualificationBatch(tuple(QualificationResult(c.canonical_id,'EXACT',b,c,())
            for c,b in zip(contracts,bindings)),AT)),
        capabilities=AsyncMock(return_value=dict(feeds=['IBKR_LIVE'],default_feed='IBKR_LIVE')),
        raw_snapshot=AsyncMock(return_value=OptionMarketSnapshot('native-pages',quotes,(),True,0,AT)))
    result=await module.native_chain(N(proposals=N(market=market,feed=None)),target,draft.spec.legs,'10')
    requests=[call.args[1] for call in market.contracts.await_args_list]
    assert [r.cursor for r in requests]==[None,'opaque-1','opaque-2']
    assert all(replace(r,cursor=None)==requests[0] for r in requests)
    assert all(call.args[0] is target for call in market.contracts.await_args_list)
    assert requests[0].limit==10
    assert market.resolve.await_args.args[1].contracts==contracts
    snapshot=market.raw_snapshot.await_args.args[1]
    assert snapshot.bindings==bindings and snapshot.purpose=='RESEARCH'
    assert result['normalized_context']['snapshot_id']=='native-pages' and result['availability']=='UNAVAILABLE'
    assert {'GREEKS_MISSING','OI_MISSING'}<=set(result['reason_codes'])


@pytest.mark.asyncio
@pytest.mark.parametrize('pages,code',[
    ([ContractPage((contract(600),),None,False,AT)],'CHAIN_SNAPSHOT_INCOMPLETE'),
    ([ContractPage((contract(600),),'a',False,AT),ContractPage((contract(600),),None,True,AT)],'CHAIN_SNAPSHOT_INCOMPLETE'),
    ([ContractPage((),'a',False,AT),ContractPage((),'a',False,AT)],'CHAIN_SNAPSHOT_INCOMPLETE'),
    ([ContractPage(tuple(contract(i) for i in range(590,601)),None,True,AT)],'CHAIN_SNAPSHOT_INCOMPLETE'),
    ([ContractPage((),str(i),False,AT) for i in range(10)],'CHAIN_SCOPE_TOO_WIDE'),
])
async def test_broken_or_unbounded_catalog_never_advances_to_scoring(pages,code):
    draft=saved();target=draft.spec.execution_target
    market=N(underlying_snapshot=AsyncMock(return_value=N(underlying='SPY',bid='599',ask='601',observed_at=AT,as_of=AT)),
        contracts=AsyncMock(side_effect=pages),resolve=AsyncMock(),raw_snapshot=AsyncMock())
    with pytest.raises(OptionDomainError,match=code):
        await module.native_chain(N(proposals=N(market=market,feed=None)),target,draft.spec.legs,'10')
    market.resolve.assert_not_awaited();market.raw_snapshot.assert_not_awaited()
    assert market.contracts.await_count<=10


@pytest.mark.asyncio
async def test_exact_limit_is_allowed_only_when_the_tenth_native_page_is_complete():
    target=saved().spec.execution_target
    contracts=tuple(contract(i) for i in range(550,650))
    pages=[ContractPage(contracts[i:i+10],str(i+10) if i<90 else None,i==90,AT) for i in range(0,100,10)]
    market=N(contracts=AsyncMock(side_effect=pages))
    assert await module.native_contracts(market,target,query(target))==contracts
    assert market.contracts.await_count==10


@pytest.mark.asyncio
async def test_transport_failure_on_a_later_page_propagates_without_partial_qualification():
    draft=saved();target=draft.spec.execution_target
    failure=OptionDomainError('BROKER_OPTIONS_TRANSPORT_UNAVAILABLE','Native transport failed.',status=503)
    market=N(underlying_snapshot=AsyncMock(return_value=N(underlying='SPY',bid='599',ask='601',observed_at=AT,as_of=AT)),
        contracts=AsyncMock(side_effect=[ContractPage((contract(600),),'next',False,AT),failure]),resolve=AsyncMock())
    with pytest.raises(OptionDomainError,match='BROKER_OPTIONS_TRANSPORT_UNAVAILABLE'):
        await module.native_chain(N(proposals=N(market=market,feed=None)),target,draft.spec.legs,'10')
    market.resolve.assert_not_awaited()
