from __future__ import annotations

from datetime import date

import pytest

from ib_async import Future

from src.ib.contract_builder import (
    FUTURE_EXCHANGE_FALLBACKS,
    ContractParams,
    IBContractFactory,
    _infer_future_expiry,
    _nearest_vix_expiry,
    _vix_monthly_settlement,
)


@pytest.mark.parametrize(
    "year, month, expected",
    [
        (2024, 3, date(2024, 3, 20)),
        (2024, 4, date(2024, 4, 17)),
        (2025, 1, date(2025, 1, 22)),
    ],
)
def test_vix_monthly_settlement_matches_third_friday_minus_thirty(
    year: int, month: int, expected: date
) -> None:
    assert _vix_monthly_settlement(year, month) == expected


@pytest.mark.parametrize(
    "today, offset, expected",
    [
        (date(2024, 3, 10), 0, "20240320"),
        (date(2024, 3, 21), 0, "20240417"),
        (date(2024, 3, 21), 1, "20240522"),
    ],
)
def test_nearest_vix_expiry_rolls_forward(today: date, offset: int, expected: str) -> None:
    assert _nearest_vix_expiry(today=today, offset=offset) == expected


def test_infer_future_expiry_handles_vix_symbol() -> None:
    metadata: dict[str, object] = {}
    expiry = _infer_future_expiry("VX", metadata, today=date(2024, 3, 10))
    assert expiry == "20240320"


def test_infer_future_expiry_respects_vix_offset() -> None:
    metadata: dict[str, object] = {"expiry_offset": 2}
    expiry = _infer_future_expiry("VX", metadata, today=date(2024, 3, 21))
    assert expiry == "20240619"


def test_vix_future_defaults_to_cboe_exchange() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="VX", sec_type="FUT")

    result = factory.build(params)

    assert result.exchange == "CBOE"
    assert result.contract.exchange == "CBOE"
    assert getattr(result.contract, "primaryExchange", None) in (None, "")


def test_vix_future_smart_exchange_sets_primary_hint() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="VX", sec_type="FUT", exchange="SMART")

    result = factory.build(params)

    assert result.exchange == "CBOE"
    assert result.contract.exchange == "CBOE"
    assert getattr(result.contract, "primaryExchange", None) == "SMART"


def test_vix_symbol_defaults_to_cboe_exchange() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="VIX", sec_type="FUT")

    result = factory.build(params)

    assert result.exchange == "CBOE"
    assert result.contract.exchange == "CBOE"
    assert getattr(result.contract, "primaryExchange", None) in (None, "")


def test_future_exchange_fallbacks_include_cboe_variations() -> None:
    assert FUTURE_EXCHANGE_FALLBACKS.get("CBOE") == ("CBOE", "CFE")
    assert FUTURE_EXCHANGE_FALLBACKS.get("CFE") == ("CFE", "CBOE")
