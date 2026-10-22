from copy import deepcopy

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_activation import AccountAdmissionActivation
from tests.risk_service.test_flat_paper_renewal import case


def revision_case():
    current, old, policy, account, _ = case()
    old.update(policy_id=policy.policy_id, revision=1)
    policy=policy.model_copy(update={'revision':2,'max_open_risk_cash':'90000','bp_limit_cash':'95000'})
    current.update(max_open_risk_cash='500',bp_limit_cash='10000')
    return current, old, policy, account


def test_newer_configured_paper_revision_can_raise_flat_account_budget_without_phase_change():
    values=revision_case();before=deepcopy(values[:2])
    AccountAdmissionActivation._flat_paper_revision(*values)
    assert values[:2]==before


@pytest.mark.parametrize('issue',['live','same_revision','other_policy','other_account','phase','positions','unresolved','orders','stocks','incomplete_stocks','open_risk','certification'])
def test_paper_budget_revision_preserves_account_and_active_exposure_boundaries(issue):
    current,old,policy,account=revision_case();o=account.observation
    if issue=='live':o.execution_target.environment='LIVE'
    elif issue=='same_revision':old['revision']=2
    elif issue=='other_policy':old['policy_id']='other'
    elif issue=='other_account':old['account']['account_id']='other'
    elif issue=='phase':old['paper_phase']='S19_CASH_SECURED_PUT'
    elif issue=='positions':o.positions=[object()]
    elif issue=='unresolved':o.unresolved_positions=[object()]
    elif issue=='orders':o.open_order_refs=['native-order']
    elif issue=='stocks':o.stock_inventory.positions=[object()]
    elif issue=='incomplete_stocks':o.stock_inventory.complete=False
    elif issue=='open_risk':current['open_risk_cash']='1'
    elif issue=='certification':old['cash_estimator_certification']='PAPER_CERTIFIED'
    with pytest.raises(OptionDomainError,match='ADMISSION_POLICY_CONFLICT'):
        AccountAdmissionActivation._flat_paper_revision(current,old,policy,account)
