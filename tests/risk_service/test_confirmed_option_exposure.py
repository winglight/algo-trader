from decimal import Decimal
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.confirmed_option_exposure import bounded_risk, check_confirmed_open_capacity
from tests.orders.test_options_groups_mariadb import confirmed_open, inputs
from tests.risk_service.test_account_limits_decoupled import TARGET, seed, setup


def evidence():
    db, repository = setup()
    key = seed(db, generation=2)
    db.checkpoints[key] = dict(profile_id=TARGET.profile_id, generation=TARGET.expected_generation, complete=True)
    old_target = TARGET.model_copy(update={'expected_generation': 2})
    spec, reserved = inputs(old_target)
    command = confirmed_open(reserved)
    group = command.order_group
    opening = dict(group_id=group.order_group_id, status='PENDING', payload_hash=command.payload_hash,
        request=canonical_bytes(command.model_dump(mode='json')), frozen_spec=canonical_bytes(spec.model_dump(mode='json')))
    db.openings[key] = [opening]
    return db, repository, key, spec, group, opening


@pytest.mark.asyncio
async def test_current_occupation_counts_confirmed_orders_from_before_reconnect_and_retained_risk_claims():
    db, repository, key, spec, group, opening = evidence()
    expected = bounded_risk(spec, group)
    view = await repository.account_limits(TARGET)
    assert expected > 0 and view.budget_available
    assert Decimal(view.open_risk_cash) == expected
    assert view.claimed_risk_cash == '3'
    assert db.budgets[key]['generation'] == 2

    # A terminal order only occupies the complete combinations still owned.
    opening['status'] = 'FILLED'
    db.inventory[key] = [dict(group_id=group.order_group_id, leg_id=leg.leg_id, quantity=Decimal(leg.ratio))
        for leg in spec.legs]
    view = await repository.account_limits(TARGET)
    assert Decimal(view.open_risk_cash) == bounded_risk(spec, group, groups=1)

    db.checkpoints[key]['complete'] = False
    view = await repository.account_limits(TARGET)
    assert not view.budget_available and view.open_risk_cash is None


@pytest.mark.asyncio
async def test_residual_legs_do_not_appear_as_zero_occupation():
    db, repository, key, spec, group, opening = evidence()
    opening['status'] = 'FILLED'
    leg = spec.legs[0]
    db.inventory[key] = [dict(group_id=group.order_group_id, leg_id=leg.leg_id, quantity=Decimal(leg.ratio))]
    view = await repository.account_limits(TARGET)
    assert not view.budget_available and view.open_risk_cash is None


@pytest.mark.asyncio
async def test_dispatch_cap_consumes_confirmed_and_claimed_risk_and_preserves_halt():
    db, _, key, spec, group, _ = evidence()
    opening_risk = bounded_risk(spec, group)
    limit = {'max_open_risk_cash': opening_risk + 3}
    budget = {'global_halt': False, 'option_recovery_required': False}

    class Session:
        async def execute(self, sql, params):
            assert params == {'key': key}
            if 'FOR UPDATE' in sql:
                if 'account_exposure_budget' in sql:
                    return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: budget))
                if 'account_exposure_limits' in sql:
                    return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: limit))
                assert "owner_domain='OPTIONS'" in sql
                return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [{'held_risk_cash': Decimal(3)}]))
            return await db.execute(sql, params)

    session = Session()
    await check_confirmed_open_capacity(session, TARGET, additional_risk=0)
    with pytest.raises(OptionDomainError, match='ACCOUNT_RISK_EXCEEDED'):
        await check_confirmed_open_capacity(session, TARGET, additional_risk=Decimal(1))
    db.checkpoints[key]['generation'] = 2
    await check_confirmed_open_capacity(session, TARGET, additional_risk=0)
    db.checkpoints[key]['profile_id'] = 'other-profile'
    with pytest.raises(OptionDomainError, match='ACCOUNT_RISK_USAGE_UNAVAILABLE'):
        await check_confirmed_open_capacity(session, TARGET, additional_risk=0)
    budget['global_halt'] = True
    with pytest.raises(OptionDomainError, match='ACCOUNT_HALTED'):
        await check_confirmed_open_capacity(session, TARGET, additional_risk=0)
