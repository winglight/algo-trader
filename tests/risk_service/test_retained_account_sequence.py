from copy import deepcopy
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_repository import retained_account_sequence


def case():
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='owned',profile_id='paper',expected_generation=90)
    old=dict(account_sequence=5118,observation=dict(execution_target={**target.model_dump(mode='json'),'expected_generation':11},
        quality_reasons=['IB_POSITION_COST_UNIT_UNVERIFIED']),blocking_reasons=[])
    return target,old


def test_previous_policy_quality_is_not_reused_as_current_permission_or_funds():
    target,old=case();before=deepcopy(old)
    assert retained_account_sequence(old,digest(old),target)==5118
    assert old==before


@pytest.mark.parametrize('change',['hash','account','future','bool_sequence'])
def test_previous_sequence_remains_hash_bound_and_account_scoped(change):
    target,old=case();hash=digest(old)
    if change=='hash':old['blocking_reasons']=['modified']
    elif change=='account':old['observation']['execution_target']['account_id']='other';hash=digest(old)
    elif change=='future':old['observation']['execution_target']['expected_generation']=91;hash=digest(old)
    else:old['account_sequence']=True;hash=digest(old)
    with pytest.raises(OptionDomainError):retained_account_sequence(old,hash,target)
