from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.market_data.routes.subscription import get_latest_ticker
from src.market_data.service import RealTimeDataUnavailableError


class _Service:
    def __init__(self) -> None:
        self.get_latest_ticker_by_symbol = AsyncMock()
        self.get_latest_ticker = AsyncMock()


@pytest.mark.asyncio
async def test_get_latest_ticker_uses_symbol_lookup() -> None:
    service = _Service()
    service.get_latest_ticker_by_symbol.return_value = {"symbol": "MNQ", "last": 1.0}

    payload = await get_latest_ticker(
        symbol="MNQ",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        snapshot=True,
        service=service,  # type: ignore[arg-type]
    )

    assert payload["symbol"] == "MNQ"
    service.get_latest_ticker_by_symbol.assert_awaited_once_with(
        "MNQ",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        ensure_snapshot=True,
        snapshot=True,
    )


@pytest.mark.asyncio
async def test_get_latest_ticker_symbol_missing_maps_to_503() -> None:
    service = _Service()
    service.get_latest_ticker_by_symbol.side_effect = RealTimeDataUnavailableError(
        "missing",
        reason="symbol_missing",
    )

    with pytest.raises(HTTPException) as exc_info:
        await get_latest_ticker(
            symbol="MNQ",
            sec_type=None,
            exchange=None,
            currency=None,
            local_symbol=None,
            snapshot=True,
            service=service,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_get_latest_ticker_falls_back_to_symbol_lookup_when_subscription_missing() -> None:
    service = _Service()
    service.get_latest_ticker.side_effect = RealTimeDataUnavailableError(
        "missing",
        reason="subscription_missing",
    )
    service.get_latest_ticker_by_symbol.return_value = {
        "subscription_id": "M2K",
        "symbol": "M2K",
        "last": 2.0,
    }

    payload = await get_latest_ticker(
        symbol=None,
        subscription_id="M2K",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        snapshot=True,
        service=service,  # type: ignore[arg-type]
    )

    assert payload["symbol"] == "M2K"
    service.get_latest_ticker.assert_awaited_once_with(
        "M2K",
        force_refresh=True,
        snapshot=True,
    )
    service.get_latest_ticker_by_symbol.assert_awaited_once_with(
        "M2K",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        ensure_snapshot=True,
        snapshot=True,
    )
