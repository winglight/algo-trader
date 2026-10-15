import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.risk_service.options_entry_service import OptionEntryService


@pytest.mark.asyncio
async def test_first_review_collects_account_instead_of_requiring_warm_cache():
    target = object()
    account = SimpleNamespace(snapshot=AsyncMock(side_effect=RuntimeError('current account requested')))
    guardian = SimpleNamespace(account=account, market=SimpleNamespace(
        calendar=AsyncMock(return_value=object()), snapshot=AsyncMock(return_value=object())), require_new_entry=lambda: None)
    policies = SimpleNamespace(policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {})))
    service = OptionEntryService(guardian, policies=policies)
    request = SimpleNamespace(context=target, model_policy=None, assessment_phase="ENTRY", spec=SimpleNamespace(legs=[], bindings=[],
        entry_policy=SimpleNamespace(schedule=None, underlying_trigger=None, trade_date='2026-10-13', max_quote_age_ms=3000, max_leg_skew_ms=1000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
            patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
            patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
            pytest.raises(RuntimeError, match='current account requested'):
        await service.evidence(request)
    guardian.market.calendar.assert_awaited_once()
    guardian.market.snapshot.assert_awaited_once()
    account.snapshot.assert_awaited_once_with(target, refresh=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('calculation_fails', [False, True])
async def test_model_calculation_and_account_refresh_overlap_after_qualification(calculation_fails):
    qualified, calculating, refreshing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = object()
    async def inputs(*args):
        qualified.set()
        return object()
    async def calculate(*args):
        assert qualified.is_set()
        calculating.set()
        await refreshing.wait()
        if calculation_fails:
            raise RuntimeError('calculation failed')
        return SimpleNamespace(inputs=SimpleNamespace(market=object()))
    completed = []
    async def refresh(*args, **kwargs):
        assert qualified.is_set()
        refreshing.set()
        await calculating.wait()
        completed.append('account')
        return observed
    account = SimpleNamespace(snapshot=AsyncMock(side_effect=refresh))
    guardian = SimpleNamespace(account=account, market=SimpleNamespace(calendar=AsyncMock(return_value=object())),
        require_new_entry=lambda: None)
    service = OptionEntryService(guardian, policies=SimpleNamespace(
        policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {}))))
    request = SimpleNamespace(context=object(), model_policy=object(), assessment_phase='ENTRY',
        spec=SimpleNamespace(legs=[], bindings=[], entry_policy=SimpleNamespace(schedule=None,
            underlying_trigger=None, trade_date='2026-10-13')))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
            patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
            patch('src.risk_service.options_model_entry.collect_model_inputs', side_effect=inputs), \
            patch('src.risk_service.options_model_entry.calculate_model_evidence', side_effect=calculate), \
            patch('src.risk_service.options_entry_service.assess_entry', side_effect=RuntimeError('assessment reached')) as assess:
        async with asyncio.timeout(2):
            with pytest.raises(RuntimeError, match='calculation failed' if calculation_fails else 'assessment reached'):
                await service.evidence(request)
        assert completed == ['account']
        account.snapshot.assert_awaited_once_with(request.context, refresh=True)
        if calculation_fails:
            assess.assert_not_called()
        else:
            assert assess.call_args.args[1] is observed
