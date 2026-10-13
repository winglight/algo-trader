from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.risk_service.options_entry_service import OptionEntryService


@pytest.mark.asyncio
async def test_first_review_collects_account_instead_of_requiring_warm_cache():
    target = object()
    account = SimpleNamespace(snapshot=AsyncMock(return_value=object()))
    guardian = SimpleNamespace(account=account, market=SimpleNamespace(
        calendar=AsyncMock(side_effect=RuntimeError('next input'))), require_new_entry=lambda: None)
    policies = SimpleNamespace(policy=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {})))
    service = OptionEntryService(guardian, policies=policies)
    request = SimpleNamespace(context=target, spec=SimpleNamespace(legs=[], bindings=[],
        entry_policy=SimpleNamespace(trade_date='2026-10-13')))
    with patch('src.risk_service.options_entry_service.OptionEntryPolicyEvidence.model_validate'), \
            patch('src.risk_service.options_entry_service.OptionMarketCalendarQuery'), \
            pytest.raises(RuntimeError, match='next input'):
        await service.evidence(request)
    account.snapshot.assert_awaited_once_with(target, refresh=True)
