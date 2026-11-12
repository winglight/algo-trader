from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch
import json
from pathlib import Path
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from tests.broker_runner.test_options_certification import native
from src.risk_service.plan_preparation import review_preparation


def saved_spec():
    raw=json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    return OptionExecutionSpec.model_validate(raw)


@pytest.mark.asyncio
async def test_slow_account_collection_refreshes_expired_metadata_once_without_a_quote_or_permit():
    spec=saved_spec()
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='PLAN_REVIEW',
        command_id='prep',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    now=datetime.now(timezone.utc)
    first=N(expires_at=utc_string(now-timedelta(seconds=1)),query=object())
    fresh=N(expires_at=utc_string(now+timedelta(seconds=30)))
    caps=native(market_scope(spec.execution_target))
    old=replace(caps,observed_at=utc_string(now-timedelta(seconds=31)),expires_at=utc_string(now-timedelta(seconds=1)))
    market=N(calendar=AsyncMock(side_effect=[first,fresh]),capabilities=AsyncMock(side_effect=[old,caps]),snapshot=AsyncMock())
    account=object()
    guardian=N(require_new_entry=Mock(side_effect=AssertionError('Entry is paused')),
        admission_activation=N(check_entry_phase=AsyncMock(side_effect=AssertionError('No activation during review'))),
        market=market,account=N(snapshot=AsyncMock(return_value=account)))
    service=N(guardian=guardian,policies=N(policy=AsyncMock(return_value=object())))
    with patch('src.risk_service.plan_preparation.assess_preparation',side_effect=RuntimeError('fresh assessment')) as assess:
        with pytest.raises(RuntimeError,match='fresh assessment'):
            await review_preparation(service,request)
    assert market.calendar.await_count==2
    assert market.calendar.await_args.args==(first.query,)
    assert market.capabilities.await_count==2
    assert assess.call_args.args[1:3]==(account,fresh)
    market.snapshot.assert_not_awaited()
    guardian.account.snapshot.assert_awaited_once_with(spec.execution_target,refresh=True)
    guardian.require_new_entry.assert_not_called()
    guardian.admission_activation.check_entry_phase.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_rejects_an_entry_request_without_reading_or_granting_authority():
    spec=saved_spec()
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='ENTRY',
        command_id='entry',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    policies=N(policy=AsyncMock())
    result=await review_preparation(N(policies=policies),request)
    assert result.prepared is False and result.reasons==['PLAN_PREPARATION_SCOPE_INVALID']
    policies.policy.assert_not_awaited()
