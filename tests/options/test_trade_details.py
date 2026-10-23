from types import SimpleNamespace as N
from src.options_service.trade_details import trade_details


def test_partial_fills_and_zero_fees_have_readable_weighted_prices():
    leg=N(leg_id='L1',contract=N(model_dump=lambda **kwargs:dict(contract_id='contract',underlying='SPY')))
    fills=[N(leg_id='L1',is_bust=False,order_group_id=group,contracts=qty,price=price,fill_id=identity,effective_at='2026-10-22T14:00:00Z')
        for identity,group,qty,price in [('a','open',1,'2'),('b','open',2,'3'),('c','close',3,'4')]]
    evidence=N(fills=fills,fee_revisions=[N(fill_id=f.fill_id,fee_cash='0') for f in fills],
        protection=N(groups=[N(order_group=N(order_group_id='open',action='OPEN')),N(order_group=N(order_group_id='close',action='CLOSE'))]))
    result=trade_details(N(legs=[leg]),evidence)[0]
    assert result['opened_contracts']==result['closed_contracts']==3
    assert result['entry_average']=='2.666667' and result['exit_average']=='4' and result['fees_cash']=='0'
    evidence.fee_revisions=[]
    assert trade_details(N(legs=[leg]),evidence)[0]['fees_cash'] is None
    evidence.fills=[]
    result=trade_details(N(legs=[leg]),evidence)[0]
    assert result['entry_average'] is None and result['opened_contracts']==0
