"""Synthetic regression probes for the final-assessment evidence boundary."""
from datetime import timedelta
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from test_options_entry_quote_cohort import fixture, policy, NOW
from src.risk_service.options_entry_service import OptionEntryService, refresh_quote_cohort
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string

@pytest.mark.asyncio
async def test_hard_five_second_account_bound_controls_reacquisition():
    clock, Clock, request, service, account, market, old = fixture()
    request.spec.risk_policy.account_snapshot_max_age_ms = 10000
    account.observation.as_of = utc_string(NOW-timedelta(seconds=6))
    service.guardian.account.snapshot.return_value = N(observation=N(as_of=utc_string(NOW)))
    with patch('src.risk_service.options_entry_service.datetime', Clock):
        result = await refresh_quote_cohort(service, request, 'query', account, market, policy(NOW))
    assert result[0] is service.guardian.account.snapshot.return_value
    service.guardian.account.snapshot.assert_awaited_once()

@pytest.mark.asyncio
async def test_final_calendar_refresh_cannot_leave_fee_cohort_expired():
    clock, Clock, _, _, account, market, _ = fixture()
    calendar = N(expires_at=utc_string(NOW-timedelta(seconds=1)), query='calendar-query')
    async def read_calendar(*args):
        if read_calendar.calls:
            clock[0] += timedelta(seconds=6)
            return N(expires_at=utc_string(clock[0]+timedelta(minutes=1)))
        read_calendar.calls += 1
        return calendar
    read_calendar.calls = 0
    async def read_funds(*args, **kwargs):return N(observation=N(as_of=utc_string(clock[0])))
    async def read_quote(*args):return N(expires_at=utc_string(clock[0]+timedelta(seconds=3)))
    async def read_policy(*args):return policy(clock[0])
    guardian=N(account=N(snapshot=AsyncMock(side_effect=read_funds)),
        market=N(calendar=AsyncMock(side_effect=read_calendar),snapshot=AsyncMock(side_effect=read_quote)),require_new_entry=lambda:None)
    service=OptionEntryService(guardian,policies=N(policy=AsyncMock(side_effect=read_policy)))
    request=N(context=object(),model_policy=None,assessment_phase='ENTRY',spec=N(legs=[],bindings=[],
        entry_policy=N(schedule=None,underlying_trigger=None,closed_bar_trigger=None,trade_date='2026-11-13',max_quote_age_ms=3000,max_leg_skew_ms=1000),
        risk_policy=N(account_snapshot_max_age_ms=5000)))
    class Reached(Exception):pass
    def assess(request,funds,quotes,calendar,costs,**kwargs):
        assert kwargs['now']-utc_datetime(costs.as_of)<timedelta(seconds=5)
        raise Reached()
    with patch('src.risk_service.options_entry_service.datetime',Clock), \
         patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate',side_effect=lambda wire:N(**wire)), \
         patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
         patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
         patch('src.risk_service.options_entry_service.assess_entry',side_effect=assess):
        with pytest.raises(Reached):await service.evidence(request)
