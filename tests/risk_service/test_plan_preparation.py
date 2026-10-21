from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.market_reads import market_scope
from tests.options.test_workspace_estimate_proof import saved
from tests.broker_runner.test_options_certification import native
from src.risk_service.plan_preparation import review_preparation


@pytest.mark.asyncio
async def test_slow_account_collection_refreshes_expired_metadata_once_without_a_quote_or_permit():
    spec=saved().spec
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,assessment_phase='PLAN_REVIEW',
        command_id='prep',round_id='no-round',order_group_id='no-order',intent_id='no-intent')
    now=datetime.now(timezone.utc)
    first=N(expires_at=utc_string(now-timedelta(seconds=1)),query=object())
    fresh=N(expires_at=utc_string(now+timedelta(seconds=30)))
    caps=native(market_scope(spec.execution_target))
    old=replace(caps,observed_at=utc_string(now-timedelta(seconds=31)),expires_at=utc_string(now-timedelta(seconds=1)))
    market=N(calendar=AsyncMock(side_effect=[first,fresh]),capabilities=AsyncMock(side_effect=[old,caps]),snapshot=AsyncMock())
    account=object()
    guardian=N(require_new_entry=lambda:None,market=market,account=N(snapshot=AsyncMock(return_value=account)))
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
