from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.market_data.routes.subscription import get_latest_bar
from src.market_data.service import RealTimeDataUnavailableError


class _Service:
    def __init__(self) -> None:
        self.get_latest_bar_by_symbol = AsyncMock()


@pytest.mark.asyncio
async def test_get_latest_bar_symbol_lookup_maps_force_refresh_to_ensure_snapshot() -> None:
    service = _Service()
    service.get_latest_bar_by_symbol.return_value = {"subscription_id": "MNQ", "close": 1.0}

    payload = await get_latest_bar(
        symbol="MNQ",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        timeframe="bar_1h",
        force_refresh=False,
        service=service,  # type: ignore[arg-type]
    )

    assert payload["subscription_id"] == "MNQ"
    service.get_latest_bar_by_symbol.assert_awaited_once_with(
        "MNQ",
        timeframe="bar_1h",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        ensure_snapshot=False,
    )


@pytest.mark.asyncio
async def test_get_latest_bar_symbol_lookup_defaults_to_snapshot() -> None:
    service = _Service()
    service.get_latest_bar_by_symbol.return_value = {"subscription_id": "MNQ|bar_1h", "close": 1.0}

    payload = await get_latest_bar(
        symbol="MNQ",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        timeframe="bar_1h",
        service=service,  # type: ignore[arg-type]
    )

    assert payload["subscription_id"] == "MNQ|bar_1h"
    service.get_latest_bar_by_symbol.assert_awaited_once_with(
        "MNQ",
        timeframe="bar_1h",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
        ensure_snapshot=True,
    )


@pytest.mark.asyncio
async def test_get_latest_bar_symbol_missing_maps_to_503() -> None:
    service = _Service()
    service.get_latest_bar_by_symbol.side_effect = RealTimeDataUnavailableError(
        "missing",
        reason="symbol_missing",
    )

    with pytest.raises(HTTPException) as exc_info:
        await get_latest_bar(
            symbol="MNQ",
            sec_type=None,
            exchange=None,
            currency=None,
            local_symbol=None,
            timeframe=None,
            force_refresh=False,
            service=service,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 503
