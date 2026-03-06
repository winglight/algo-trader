from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.market_data.routes.subscription import get_latest_ticker
from src.market_data.service import RealTimeDataUnavailableError


class _Service:
    def __init__(self) -> None:
        self.get_latest_price = AsyncMock()
        self.get_latest_ticker_by_symbol = AsyncMock()


@pytest.mark.asyncio
async def test_get_latest_ticker_prefers_subscription_id_lookup() -> None:
    service = _Service()
    service.get_latest_price.return_value = {"subscription_id": "MNQ", "last": 1.0}

    payload = await get_latest_ticker(
        subscription_id="MNQ",
        symbol="MNQ",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        snapshot=True,
        service=service,  # type: ignore[arg-type]
    )

    assert payload["subscription_id"] == "MNQ"
    service.get_latest_price.assert_awaited_once_with(
        "MNQ",
        force_refresh=True,
        snapshot=True,
    )
    service.get_latest_ticker_by_symbol.assert_not_called()


@pytest.mark.asyncio
async def test_get_latest_ticker_subscription_missing_maps_to_404() -> None:
    service = _Service()
    service.get_latest_price.side_effect = RealTimeDataUnavailableError(
        "missing",
        reason="subscription_missing",
    )

    with pytest.raises(HTTPException) as exc_info:
        await get_latest_ticker(
            subscription_id="missing",
            symbol=None,
            sec_type=None,
            exchange=None,
            currency=None,
            local_symbol=None,
            snapshot=True,
            service=service,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 404
