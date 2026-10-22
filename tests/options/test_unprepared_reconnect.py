"""A PAPER reconnect can retire a monitor only through the original Risk fence."""
import json
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import asyncio
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.entry_client import OptionEntryOutcome
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.service import LocalOptionsService


def case():
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    entry=OptionEntryRequest(context=spec.execution_target,spec=spec,command_id='old-command',round_id='old-round',order_group_id='old-group',intent_id='old-intent')
    current=dict(round_id=entry.round_id,state='PREPARING',preparation=None,accepted=None,grant=dict(status='CLAIMED'))
    actor=object.__new__(LocalOptionsService)
    actor.guard=N(current=AsyncMock(return_value=entry.context.model_copy(update=dict(expected_generation=entry.context.expected_generation+1))))
    actor.risk=N(cancel_preparation=AsyncMock(return_value=OptionEntryOutcome.create(entry,'CANCELED',reasons=['ENTRY_CANCELED_BEFORE_PREPARATION'])))
    actor.repository=N(transition=AsyncMock(),round=AsyncMock(return_value=current))
    return actor,current,entry


@pytest.mark.asyncio
async def test_reconnect_releases_monitor_only_after_durable_no_prepare_fence():
    actor,current,entry=case()
    result=await actor.cancel_unprepared_reconnect(current,entry)
    actor.risk.cancel_preparation.assert_awaited_once_with(entry)
    assert result['state']=='CANCELED' and result['grant']['status']=='REVOKED'
    assert result['resolution']['request']==entry.model_dump(mode='json')
    actor.repository.transition.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[dict(environment='LIVE'),dict(profile_id='other'),dict(broker='other'),dict(expected_generation=0)])
async def test_another_identity_cannot_clear_an_old_round(change):
    actor,current,entry=case();before=deepcopy(current)
    actor.guard.current.return_value=actor.guard.current.return_value.model_copy(update=change)
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        await actor.cancel_unprepared_reconnect(current,entry)
    actor.risk.cancel_preparation.assert_not_awaited()
    actor.repository.transition.assert_not_awaited()
    assert current==before


@pytest.mark.asyncio
async def test_concurrent_risk_preparation_wins_and_is_never_classified_as_canceled():
    actor,current,entry=case();before=deepcopy(current)
    actor.risk.cancel_preparation.return_value=OptionEntryOutcome.model_construct(request=entry,state='PREPARED')
    with pytest.raises(OptionDomainError,match='ENTRY_RESOLUTION_REQUIRES_RECONCILIATION'):
        await actor.cancel_unprepared_reconnect(current,entry)
    actor.repository.transition.assert_not_awaited()
    assert current==before


@pytest.mark.asyncio
@pytest.mark.parametrize('code',['OPTION_CONTEXT_REQUIRED','EXECUTION_TARGET_CHANGED'])
async def test_original_guard_rejection_routes_through_same_account_generation_fence(code):
    actor,current,entry=case()
    current['entry_request']=entry.model_dump(mode='json')
    from weakref import WeakValueDictionary
    actor.worker_locks=WeakValueDictionary()
    actor.guard.guard=AsyncMock(side_effect=OptionDomainError(code,'Old verified context retired'))
    await actor.advance(entry.round_id)
    actor.risk.cancel_preparation.assert_awaited_once_with(entry)
    assert current['state']=='CANCELED'
