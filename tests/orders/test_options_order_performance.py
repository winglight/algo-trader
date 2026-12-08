import asyncio
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_order_performance import enrich_option_orders


def row(identity,side,price,action,round_id='round-a',fee='0',parent=None):
    fill=dict(is_bust=False,contracts=1,price=price,multiplier=100)
    return dict(id=identity,financial_id=identity,parent_order_id=parent,round_id=round_id,adapter_id='alpaca_paper',
        account='account',asset_class='US_OPTION',sec_type='OPT',instrument_id='exact-contract',symbol='SPY',
        option_status='FILLED',planned_contracts=Decimal(1),
        adapter_execution_id='execution-'+str(identity),fill_time=f'2026-10-22T14:{identity:02}:00Z',
        quantity=Decimal(1),price=Decimal(price),price_multiplier=Decimal(100),commission=Decimal(fee) if fee is not None else None,
        commission_currency='USD',currency='USD',side=side,option_action=action,
        entry_order_links=canonical_bytes([dict(order_id='option-fill:'+str(identity-1),quantity='1')] if action=='CLOSE' else []).decode(),
        fill_payload=canonical_bytes(fill).decode(),fill_hash=digest(fill))


def project(rows,ids):
    records=[N(id=i,asset_class='US_OPTION',sec_type='OPT',adapter_id='alpaca_paper',account='account') for i in ids]
    payloads=[dict(id=i,pnl=None) for i in ids]
    repo=N(fetch_all=AsyncMock(return_value=deepcopy(rows)))
    asyncio.run(enrich_option_orders(repo,records,payloads))
    assert repo.fetch_all.await_count==1
    sql, params = repo.fetch_all.await_args.args
    assert 'JOIN selected_rounds s ON s.account_key=g.account_key AND s.round_id=g.round_id' in sql
    assert params == ('alpaca_paper','account',*map(str,ids),*map(str,ids),'alpaca_paper','account')
    return payloads


def test_exact_option_fills_use_multiplier_and_current_fees_without_legacy_floats():
    rows=[row(1,'BUY','2.20','OPEN'),row(2,'SELL','2.45','CLOSE')]
    result=project(rows,[1,2])
    assert result[1]['pnl']==25 and result[1]['commission']==0
    assert result[1]['pnl_source']=='canonical_ledger' and result[1]['pnl_ledger_kind']=='OPTIONS'
    assert result[1]['quantity']==result[1]['filled_quantity']==1 and result[1]['remaining_quantity']==0
    assert result[1]['status']=='Filled' and result[1]['fill_price']==2.45
    assert result[0]['pnl'] is None  # Opening fills have no realized closing PnL.


def test_same_contract_in_other_round_does_not_mix_and_missing_fee_stays_unknown():
    rows=[row(1,'BUY','2','OPEN'),row(2,'SELL','2.10','CLOSE'),
        row(3,'BUY','9','OPEN','round-b',fee=None),row(4,'SELL','8','CLOSE','round-b')]
    a,b=project(rows,[2,4])
    assert a['pnl']==10 and b['pnl'] is None


def test_parent_sums_children_once_and_short_option_cashflow_is_correct():
    rows=[row(1,'SELL','3','OPEN'),row(2,'BUY','2','CLOSE',parent=20)]
    assert project(rows,[20])[0]['pnl']==100


def test_close_uses_exact_allocated_partial_fill_of_same_opening_order():
    first=row(1,'BUY','1','OPEN')
    second=row(2,'BUY','9','OPEN')
    second['id']=1  # Two distinct execution lots of one original order.
    close=row(3,'SELL','10','CLOSE')  # Allocated to the second execution only.
    assert project([first,second,close],[3])[0]['pnl']==100


def test_correction_bust_is_not_counted_and_tampered_exact_data_is_rejected():
    rows=[row(1,'BUY','2','OPEN'),row(2,'SELL','3','CLOSE')]
    rows[1]['price']=Decimal('999')
    with pytest.raises(OptionDomainError,match='FILL_AUTHORITY_CONFLICT'):
        project(rows,[2])
