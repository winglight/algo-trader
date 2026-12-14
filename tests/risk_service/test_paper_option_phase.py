from copy import deepcopy
from types import SimpleNamespace as N
from decimal import Decimal
import json

import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
from src.risk_service.exposure_activation import AccountAdmissionActivation,AccountAdmissionPolicies
from src.risk_service.paper_option_phase import require_entry_phase,require_claim_phase
from tests.risk_service.test_flat_paper_renewal import case
from tests.options.test_workspace_estimate_proof import saved


def phases():
    current,old,policy,account,now=case()
    policy=policy.model_copy(update={'paper_phase':'S19_CASH_SECURED_PUT','max_open_risk_cash':'80000'})
    current['max_open_risk_cash']=Decimal('13500')
    old['expires_at']='2026-10-21T20:00:00Z'
    return current,old,policy,account,now


def test_configured_paper_phase_can_change_budget_only_with_proven_flatness():
    current,old,policy,account,now=phases()
    AccountAdmissionActivation._flat_paper_phase_change(current,old,policy,account)
    registry=AccountAdmissionPolicies(json.dumps([old,policy.model_dump(mode='json')]))
    assert registry.resolve(policy.account,now,paper_phase='S19_CASH_SECURED_PUT')==policy
    assert registry.resolve(policy.account,now).paper_phase is None
    for issue in ('positions','unresolved_positions','orders','risk','live','other_account'):
        c,o,p,a,n=phases()
        if issue=='positions':a.observation.positions=[object()]
        elif issue=='orders':a.observation.open_order_refs=['native-order']
        elif issue=='unresolved_positions':a.observation.unresolved_positions=[object()]
        elif issue=='risk':c['open_risk_cash']=Decimal('1')
        elif issue=='live':a.observation.execution_target.environment='LIVE'
        else:o['account']['account_id']='another'
        with pytest.raises(OptionDomainError,match='ADMISSION_POLICY_CONFLICT'):
            AccountAdmissionActivation._flat_paper_phase_change(c,o,p,a)


def test_stock_inventory_does_not_gate_an_options_budget_revision():
    current, old, policy, account, _ = phases()
    account.observation.stock_inventory.positions = [object()]
    account.observation.stock_inventory.complete = False
    AccountAdmissionActivation._flat_paper_phase_change(current, old, policy, account)


def test_independent_phase_rejects_ordinary_options_and_cash_entries():
    wire={'policy':{'paper_phase':'S19_CASH_SECURED_PUT'}}
    budget={'admission_evidence':json.dumps(wire),'admission_evidence_hash':digest(wire)}
    with pytest.raises(OptionDomainError,match='PAPER_PHASE_RESTRICTED'):
        require_entry_phase(budget,saved().spec)
    for owner in ['MANUAL','LEGACY']:
        with pytest.raises(OptionDomainError,match='PAPER_PHASE_RESTRICTED'):
            require_claim_phase(budget,N(owner_domain=owner))
    require_claim_phase(budget,N(owner_domain='OPTIONS'))
    with pytest.raises(ValueError,match='ADMISSION_POLICY_INVALID'):
        AccountAdmissionActivate(context=saved().spec.execution_target.model_copy(update={'environment':'LIVE'}),command_id='no-live-phase',paper_phase='S19_CASH_SECURED_PUT')
