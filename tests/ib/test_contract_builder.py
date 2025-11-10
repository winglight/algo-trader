from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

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


def test_infer_future_expiry_handles_vix_index_symbol() -> None:
    metadata: dict[str, object] = {}
    expiry = _infer_future_expiry("VIX", metadata, today=date(2024, 3, 10))
    assert expiry == "20240320"


def test_infer_future_expiry_respects_vix_offset() -> None:
    metadata: dict[str, object] = {"expiry_offset": 2}
    expiry = _infer_future_expiry("VX", metadata, today=date(2024, 3, 21))
    assert expiry == "20240619"


def test_vix_future_defaults_to_cfe_exchange() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="VX", sec_type="FUT")

    result = factory.build(params)

    assert result.exchange == "CFE"
    assert result.contract.exchange == "CFE"
    assert getattr(result.contract, "primaryExchange", None) in (None, "")


def test_vix_future_smart_exchange_sets_primary_hint() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="VX", sec_type="FUT", exchange="SMART")

    result = factory.build(params)

    assert result.exchange == "CFE"
    assert result.contract.exchange == "CFE"
    assert getattr(result.contract, "primaryExchange", None) == "SMART"


def test_vix_symbol_defaults_to_cfe_exchange() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="VIX", sec_type="FUT")

    result = factory.build(params)

    assert result.exchange == "CFE"
    assert result.contract.exchange == "CFE"
    assert getattr(result.contract, "primaryExchange", None) in (None, "")


def test_ib_contract_factory_infers_vix_expiry_for_index_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    expected_expiry = "20240320"

    def fake_nearest_vix_expiry(*, today: date | None = None, offset: int = 0) -> str:
        assert offset == 0
        return expected_expiry

    monkeypatch.setattr("src.ib.contract_builder._nearest_vix_expiry", fake_nearest_vix_expiry)

    factory = IBContractFactory()
    params = ContractParams(symbol="VIX", sec_type="FUT")

    result = factory.build(params)

    contract = result.contract
    assert contract.lastTradeDateOrContractMonth == expected_expiry

    class DummyClient:
        async def qualify_contract(self, candidate: Any) -> Any:  # type: ignore[override]
            assert candidate.lastTradeDateOrContractMonth == expected_expiry
            candidate.conId = 12345
            return candidate

    qualified = asyncio.run(DummyClient().qualify_contract(contract))
    assert qualified.conId == 12345


def test_future_exchange_fallbacks_include_cboe_variations() -> None:
    assert FUTURE_EXCHANGE_FALLBACKS.get("CBOE") == ("CBOE", "CFE")
    assert FUTURE_EXCHANGE_FALLBACKS.get("CFE") == ("CFE", "CBOE")


def test_crypto_future_met_routes_to_cme_default() -> None:
    factory = IBContractFactory()
    # No exchange provided, default future exchange will be applied and then overridden
    params = ContractParams(symbol="MET", sec_type="FUT")

    result = factory.build(params)

    assert result.exchange == "CME"
    assert result.contract.exchange == "CME"
    assert getattr(result.contract, "primaryExchange", None) in (None, "")


def test_crypto_future_met_smart_exchange_sets_primary_hint() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="MET", sec_type="FUT", exchange="SMART")

    result = factory.build(params)

    assert result.exchange == "CME"
    assert result.contract.exchange == "CME"
    assert getattr(result.contract, "primaryExchange", None) == "SMART"


def test_infer_future_expiry_handles_met_monthly_contracts() -> None:
    metadata: dict[str, object] = {}
    # For monthly crypto futures, we infer YYYYMM
    expiry = _infer_future_expiry("MET", metadata, today=date(2024, 5, 1))
    assert expiry == "202405"


def test_crypto_pair_ethusdt_normalizes_to_crypto_paxos_usd() -> None:
    factory = IBContractFactory()
    params = ContractParams(symbol="ETHUSDT")

    result = factory.build(params)

    contract = result.contract
    assert result.sec_type == "CRYPTO"
    assert contract.secType == "CRYPTO"
    assert contract.symbol == "ETH"
    assert getattr(contract, "exchange", None) == "PAXOS"
    assert getattr(contract, "currency", None) == "USD"
