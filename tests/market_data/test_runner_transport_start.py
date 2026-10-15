import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.account.service import AccountDataService
from src.account.config import AccountServiceSettings
from src.market_data.service import MarketDataService
from src.market_data.config import MarketDataServiceSettings


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['account','market'])
@pytest.mark.parametrize('fails', [False,True])
async def test_consumer_start_only_opens_runner_transport_once_without_native_account_probe(kind,fails):
    client = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError('offline') if fails else None),
        connect=AsyncMock(), get_account_summary=AsyncMock())
    if kind == 'account':
        service = AccountDataService(AccountServiceSettings(allow_degraded_mode=True),ib_client_factory=lambda:client)
    else:
        service = MarketDataService(MarketDataServiceSettings(allow_degraded_mode=True),ib_client_factory=lambda:client)
    result = await service._try_connect_ib()
    assert bool(result) is (not fails)
    await asyncio.sleep(.04)
    client.start.assert_awaited_once()
    client.connect.assert_not_awaited()
    client.get_account_summary.assert_not_awaited()
