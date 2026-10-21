from decimal import Decimal
from types import SimpleNamespace as N

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import digest
from src.risk_service.options_entry_policies import OptionEntryPolicyRule
from tests.options.test_workspace_estimate_proof import saved


def rule(structure):
    return OptionEntryPolicyRule(funding_model='ALPACA_NATIVE_MLEG',account=dict(broker='ALPACA',environment='PAPER',account_id='owned'),
        policy_id='native-mleg-test',revision=1,source_ref='synthetic-official-rule-case',underlying='SPY',structure=structure,
        expiry_from='2026-10-01',expiry_through='2026-10-31',strike_min='1',strike_max='1000',max_groups=1,max_attempts=1,max_abs_entry_price='15',
        required_cash_per_group='0',required_buying_power_per_group='0',incremental_risk_cash_per_group='0',assignment_cash_per_group='0',
        opening_fee_fixed_cash='0',opening_fee_per_contract='0.65',closing_fee_fixed_cash='0',closing_fee_per_contract='0.65',
        as_of='2026-10-01T00:00:00Z',expires_at='2026-11-01T00:00:00Z')


def request(topology,price):
    base=saved().spec
    legs=[]
    for n,(right,strike,ratio) in enumerate(topology):
        contract=base.legs[0].contract.model_copy(update=dict(right=right,strike=str(strike),contract_id='opt_'+digest([right,strike])))
        legs.append(base.legs[0].model_copy(update=dict(leg_id='L'+str(n+1),contract=contract,ratio=ratio)))
    return N(context=base.execution_target,spec=base.model_copy(update=dict(groups=1,legs=legs,order_policy=base.order_policy.model_copy(update=dict(entry_signed_limit=price,max_adverse_slippage='0.03',max_attempts=1)))))


@pytest.mark.parametrize('structure,topology,price,expected',[
    ('CALL_CREDIT_VERTICAL',[('C',760,-1),('C',765,1)],'-1','502.6'),
    ('IRON_CONDOR',[('P',755,1),('P',760,-1),('C',765,-1),('C',770,1)],'-1','505.2'),
    ('IRON_BUTTERFLY',[('P',759,1),('P',760,-1),('C',760,-1),('C',761,1)],'-0.5','105.2'),
    ('CALL_BUTTERFLY',[('C',759,1),('C',760,-2),('C',761,1)],'0.2','28.2'),
    ('CALL_DEBIT_VERTICAL',[('C',760,1),('C',765,-1)],'1.5','155.6'),
])
def test_native_intrinsic_margin_adds_debit_slippage_and_both_fee_bounds(structure,topology,price,expected):
    r=rule(structure).estimate(request(topology,price))
    assert Decimal(r.required_cash_bound)==Decimal(expected)
    assert r.required_buying_power_bound==r.required_cash_bound
    assert r.assignment_cash_requirement=='0'


def test_policy_refuses_live_or_unhedged_and_different_expiries():
    value=rule('CALL_CREDIT_VERTICAL').model_dump(mode='json');value['account']['environment']='LIVE'
    with pytest.raises(ValueError,match='EXPOSURE_POLICY_INVALID'):OptionEntryPolicyRule.model_validate(value)
    r=request([('C',760,-1),('C',765,-1)],'-1')
    with pytest.raises(OptionDomainError,match='UNBOUNDED_RISK'):rule('CALL_CREDIT_VERTICAL').estimate(r)
    r=request([('C',760,-1),('C',765,1)],'-1')
    r.spec.legs[1]=r.spec.legs[1].model_copy(update={'contract':r.spec.legs[1].contract.model_copy(update={'expiry':'2026-10-10'})})
    with pytest.raises(OptionDomainError,match='EXPOSURE_ESTIMATE_UNAVAILABLE'):rule('CALL_CREDIT_VERTICAL').estimate(r)
