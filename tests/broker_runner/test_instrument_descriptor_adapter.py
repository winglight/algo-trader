"""Compare descriptor→native construction with original native economic identity."""
from types import SimpleNamespace
import pytest
from algo_trader_broker_adapter_ibkr_paper import IBKRPaperAdapter
from algo_trader_broker_adapter_ibkr_paper.contract_builder import ContractParams,IBContractFactory
from ati_shared_sdk.common.broker.instrument_query import BrokerContract
from ati_shared_sdk.common.broker.client import _contract_payload
from ati_shared_sdk.common.broker.instrument_factory import BrokerContractFactory,ContractParams as QueryParams


@pytest.mark.parametrize('params',[
    dict(symbol='SPY',sec_type='STK',exchange='SMART',currency='USD'),
    dict(symbol='MNQ',sec_type='FUT',exchange='CME',currency='USD',last_trade_date_or_contract_month='20261218',local_symbol='MNQZ6'),
    dict(symbol='VIX',sec_type='FUT',exchange='CFE',currency='USD',last_trade_date_or_contract_month='202611',trading_class='VX'),
    dict(symbol='SPY',sec_type='OPT',exchange='SMART',currency='USD',last_trade_date_or_contract_month='20261016',strike=600,right='C',multiplier='100'),
    dict(symbol='SPY',sec_type='OPT',exchange='SMART',currency='USD',con_id=12345,last_trade_date_or_contract_month='20261016',strike=600,right='P',multiplier='100'),
    dict(symbol='EURUSD',sec_type='CASH',exchange='IDEALPRO',currency='USD'),
    dict(symbol='SPX',sec_type='IND',exchange='CBOE',currency='USD')])
def test_runner_descriptor_roundtrip_keeps_exact_native_economic_identity(params):
    original=IBContractFactory().build(ContractParams(**params)).contract
    query=BrokerContract(_contract_payload(original))
    retained=dict(query)
    adapter=IBKRPaperAdapter({},client=SimpleNamespace())
    native=adapter._build_contract(query)
    assert _contract_payload(native)==_contract_payload(original)
    assert query==retained
    economic_query=BrokerContractFactory().build(QueryParams(**params)).contract
    assert type(economic_query) is BrokerContract
    assert _contract_payload(adapter._build_contract(economic_query))==_contract_payload(original)
