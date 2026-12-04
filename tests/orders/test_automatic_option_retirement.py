from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.options_lifecycle_allocation import OptionLifecycleAllocationService, automatic_choices


def lot(identity, quantity, reserved=0):
    return N(lot_id=identity, fill_id=identity, contract_id='option', signed_remaining=quantity, reserved_contracts=reserved)


def test_retirement_requires_attributable_lots_matching_native_inventory():
    event = N(contract_id='option', signed_option_contracts_delta=-2, effective_at=None, effective_date='2026-12-03')
    inventory = N(positions_complete=True, unresolved_positions=[], positions=[], as_of='2026-12-04T11:00:00Z')
    fills = {key:{'payload':{'effective_at':'2026-12-03T14:45:00Z'}} for key in ('a','b')}
    projection = N(lots={'b':lot('b',1),'a':lot('a',1)})
    chosen = automatic_choices(event, None, projection, fills, inventory)
    assert [(item.lot_id, item.contracts) for item in chosen] == [('a',1),('b',1)]
    inventory.positions = [N(contract=N(contract_id='option'), signed_contracts=1)]
    assert automatic_choices(event, None, projection, fills, inventory) is None
    event.signed_option_contracts_delta = -1
    assert automatic_choices(event, None, projection, fills, inventory) is None  # ambiguous partial retirement
    projection.lots = {'a':lot('a',2,1)}
    assert automatic_choices(event, None, projection, fills, inventory) is None  # working close holds the lot
    projection.lots = {'a':lot('a',2)}
    assert automatic_choices(event, None, projection, fills, inventory)[0].contracts == 1
    fills['a']['payload']['effective_at'] = '2026-12-04T14:45:00Z'
    assert automatic_choices(event, None, projection, fills, inventory) is None


@pytest.mark.asyncio
async def test_scoped_account_event_applies_only_unallocated_broker_retirements():
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    expiry=N(kind='EXPIRATION', revision_ref='expiry', contract_id='option', activity_id='one', effective_date='2026-12-03')
    external=N(kind='EXPIRATION', revision_ref='external', contract_id='other', activity_id='two', effective_date='2026-12-03', correction_of_revision=None)
    proof=N(observation=N(lifecycle_events=[expiry,external]), ownership=N(lots=[N(contract_id='option',signed_remaining_contracts=1)]),
            require_fresh=lambda:None, unallocated_lifecycle=['expiry','external'])
    service=OptionLifecycleAllocationService(N(runner=N(current_option_context=AsyncMock(return_value=target))),
                                          N(snapshot=AsyncMock(return_value=proof)))
    service._apply=AsyncMock()
    await service.apply_source({'unrelated'})
    service.account.snapshot.assert_not_awaited()
    await service.apply_source({account_key(target)})
    service._apply.assert_awaited_once_with(target,proof,expiry)
