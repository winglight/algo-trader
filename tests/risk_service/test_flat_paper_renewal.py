from copy import deepcopy
from datetime import datetime,timezone
from types import SimpleNamespace as N
from decimal import Decimal

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_activation import AccountAdmissionActivation,AccountAdmissionPolicy


def case():
    policy=AccountAdmissionPolicy(account=dict(broker='IBKR',environment='PAPER',account_id='owned'),policy_id='new-approved-day',
        revision=1,source_ref='user-13500',baseline_open_risk_cash='0',max_open_risk_cash='13500',bp_limit_cash='1000000',
        as_of='2026-10-20T12:00:00Z',expires_at='2026-10-20T20:00:00Z')
    old=policy.model_dump(mode='json');old.update(policy_id='old',expires_at='2026-10-19T20:00:00Z')
    current=dict(open_risk_cash=Decimal('0E-12'),max_open_risk_cash=Decimal('1000000.000000000000'),bp_limit_cash=Decimal('1000000'))
    observation=N(execution_target=N(environment='PAPER'),stock_inventory=N(complete=True,positions=[]),
        positions=[],unresolved_positions=[],open_order_refs=[])
    return current,old,policy,N(observation=observation),datetime(2026,10,20,12,50,tzinfo=timezone.utc)


def test_expired_flat_paper_renewal_can_only_narrow_configured_limits():
    values=case();before=deepcopy(values[:2])
    AccountAdmissionActivation._flat_paper_renewal(*values)
    assert values[:2]==before


@pytest.mark.parametrize('issue',['live','not_expired','positions','orders','stock','stock_unknown','open_risk','increase','certification','other_account'])
def test_policy_renewal_rejects_exposure_authority_changes_or_unproven_flatness(issue):
    current,old,policy,account,now=case();o=account.observation
    if issue=='live':o.execution_target.environment='LIVE'
    elif issue=='not_expired':old['expires_at']='2026-10-21T20:00:00Z'
    elif issue=='positions':o.positions=[object()]
    elif issue=='orders':o.open_order_refs=['order']
    elif issue=='stock':o.stock_inventory.positions=[object()]
    elif issue=='stock_unknown':o.stock_inventory=None
    elif issue=='open_risk':current['open_risk_cash']='1'
    elif issue=='increase':current['max_open_risk_cash']='100'
    elif issue=='certification':old['cash_estimator_certification']='PAPER_CERTIFIED'
    elif issue=='other_account':old['account']['account_id']='other'
    with pytest.raises(OptionDomainError,match='ADMISSION_POLICY_CONFLICT'):
        AccountAdmissionActivation._flat_paper_renewal(current,old,policy,account,now)
