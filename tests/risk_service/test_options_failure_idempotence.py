from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.risk_service.options_protection import OptionProtectionRepository


@pytest.mark.asyncio
@pytest.mark.parametrize('status,reason,closing', [
    ('ARMED', 'QUOTE_EXPIRED', False),
    ('EXIT_WORKING', 'QUOTE_EXPIRED', True),
    ('RECOVERING', 'ACCOUNT_SNAPSHOT_STALE', False),
])
async def test_same_health_condition_retains_receipt_without_another_event(status, reason, closing):
    @asynccontextmanager
    async def sessions():
        yield object()
    exposure = N(sessions=sessions, _lock=AsyncMock())
    repository = OptionProtectionRepository(exposure)
    target = N(broker='IBKR', environment='PAPER', account_id='synthetic')
    reasons = [reason] + (['EXIT_BLOCKED_PRICE'] if closing else [])
    details = N(session=N(status=status, resource_version=7), health_reasons=reasons,
        active_close_intent_id='retained-close' if closing else None)
    repository._read = AsyncMock(return_value=details)
    repository._writer = AsyncMock()
    repository._save = AsyncMock()
    result = await repository.input_failure('session', target, owner='guardian', epoch=1, reason=reason)
    assert result is details and result.session.resource_version == 7
    repository._writer.assert_awaited_once()
    repository._save.assert_not_awaited()
