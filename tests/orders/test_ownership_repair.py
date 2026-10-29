from copy import deepcopy
import pytest
from src.orders.ownership_repair import build_ownership_repair

def fixture():
    orders=[{'id':431,'symbol':'MNQ','action':'BUY','position_effect':'OPEN','strategy':'spec-deployment:44'},
            {'id':432,'symbol':'MNQ','action':'SELL','position_effect':'CLOSE','strategy':'spec-deployment:9',
             'entry_order_links':'[{"order_id":"162"}]'}]
    fills=[{'order_id':i,'adapter_id':'ibkr_paper','adapter_execution_id':str(i),'quantity':1,
            'fill_time':f'2026-10-26T16:{minute}:00Z','price':price,'commission':.61,
            'adapter_metadata':{'extensions':{'accounting':{'executionEvidence':{'account':'U1',
                'contractId':123,'sourceExecutionId':str(i)},'ownership':{'ownerId':o['strategy']}}}}}
           for i,minute,price,o in [(431,'05',29465,orders[0]),(432,'43',29425.5,orders[1])]]
    return orders,fills

def test_repair_uses_native_episode_and_preserves_original_financial_facts():
    orders,fills=fixture();original=deepcopy((orders,fills))
    plan=build_ownership_repair(orders,fills);r=plan['orders'][0]
    assert r['strategy']=='spec-deployment:44' and r['account']=='U1'
    assert r['entry_order_links'][0]['order_id']=='431'
    m=r['fills'][0]['adapter_metadata']['extensions']['accounting']
    assert m['ownershipRepair']['previousOwnership']['ownerId']=='spec-deployment:9'
    assert (orders,fills)==original

@pytest.mark.parametrize('change', ['account','contract','missing','open'])
def test_unproven_or_incomplete_episode_is_never_repaired(change):
    orders,fills=fixture()
    if change=='account':fills[1]['adapter_metadata']['extensions']['accounting']['executionEvidence']['account']='DU1'
    if change=='contract':fills[1]['adapter_metadata']['extensions']['accounting']['executionEvidence']['contractId']=456
    if change=='missing':fills[1]['adapter_metadata']['extensions']['accounting']['executionEvidence'].pop('account')
    if change=='open':fills.pop()
    with pytest.raises(ValueError):build_ownership_repair(orders,fills)
