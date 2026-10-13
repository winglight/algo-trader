import pytest
import json
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.options_normalization import ib_pending_identity


def test_api_pending_keeps_only_session_scoped_identity_without_financial_status():
    target = ExecutionTarget(broker='IBKR',environment='PAPER',account_id='paper',profile_id='ibkr_paper',expected_generation=11)
    value = dict(kind='orderStatus',native_account_ref='DU12345',state={'status':'ApiPending'},
        order=dict(account='DU12345',clientId=1,orderId=2390,permId=0,orderRef='atiopt_'+'a'*40))
    fact = ib_pending_identity(dict(source='IB_OPTION_CALLBACK',raw_payload=canonical_bytes(value)),target)
    assert [item.kind for item in fact.facts] == ['LINK']
    assert fact.facts[0].correlation.broker_order_id == 'api:1:2390'
    assert fact.facts[0].correlation.broker_order_session_key == 'IBKR_API_GENERATION_11'
    value['order']['permId']=123
    permanent = ib_pending_identity(dict(source='IB_OPTION_CALLBACK',raw_payload=canonical_bytes(value)),target)
    assert permanent.facts[0].correlation.broker_order_id == '123'
    assert permanent.facts[0].correlation.broker_order_session_key == 'IBKR_PERM_ID'
    value['order'].update(permId=0,account='U12345')
    with pytest.raises(OptionDomainError,match='actual account'):
        ib_pending_identity(dict(source='IB_OPTION_CALLBACK',raw_payload=canonical_bytes(value)),target)


def test_native_sentinel_fields_do_not_block_identity_or_other_callbacks():
    target = ExecutionTarget(broker='IBKR',environment='PAPER',account_id='paper',profile_id='ibkr_paper',expected_generation=11)
    value = dict(kind='orderStatus',native_account_ref='DU12345',state={'status':'ApiPending'},
        order=dict(account='DU12345',clientId=1,orderId=2390,permId=0,
            orderRef='atiopt_'+'a'*40, minQty=2147483647, scalePriceAdjustInterval=9223372036854775807))
    assert ib_pending_identity(dict(source='IB_OPTION_CALLBACK',raw_payload=json.dumps(value).encode()),target).facts[0].kind == 'LINK'
    value['kind']='completedOrder';value['state']['status']='Filled';value['order']['permId']=123
    assert ib_pending_identity(dict(source='IB_OPTION_CALLBACK',raw_payload=json.dumps(value).encode()),target) is None
