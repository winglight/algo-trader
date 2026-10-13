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
    request = SimpleNamespace(context=target, model_policy=None, spec=SimpleNamespace(legs=[], bindings=[],
        entry_policy=SimpleNamespace(trade_date='2026-10-13', max_quote_age_ms=3000, max_leg_skew_ms=1000)))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
            patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
            patch('src.risk_service.options_entry_service.OptionMarketQuery'), \
            pytest.raises(RuntimeError, match='current account requested'):
        await service.evidence(request)
    guardian.market.calendar.assert_awaited_once()
    guardian.market.snapshot.assert_awaited_once()
    account.snapshot.assert_awaited_once_with(target, refresh=True)
