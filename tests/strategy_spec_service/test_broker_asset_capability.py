from __future__ import annotations

from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.broker.errors import BrokerCapabilityError
from src.strategy_spec_service.service import StrategySpecService


ALPACA_CAPABILITIES = {
    "asset_classes": ["STK", "ETF"],
    "order_types": ["MKT", "LMT", "STP", "STP LMT"],
    "time_in_force": ["DAY", "GTC"],
}


def test_collect_declared_asset_classes_reads_normalized_nested_contracts() -> None:
    payload = {
        "dataSubscriptionSpec": {
            "subscriptions": [
                {"symbol": "SPY", "metadata": {"secType": "ETF"}},
                {"symbol": "AAPL", "asset_class": "STK"},
            ]
        }
    }

    assert StrategySpecService._collect_declared_asset_classes(payload) == {"ETF", "STK"}


@pytest.mark.asyncio
async def test_alpaca_rejects_future_spec_before_deployment_start(monkeypatch) -> None:
    async def provider():
        return "alpaca_paper", ALPACA_CAPABILITIES

    service = StrategySpecService(broker_capability_provider=provider)
    bundle = SimpleNamespace(
        normalized_spec={
            "dataSubscriptionSpec": {
                "subscriptions": [{"symbol": "MNQ", "secType": "FUT"}]
            }
        }
    )

    async def get_bundle(_version_id: int):
        return bundle

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    with pytest.raises(BrokerCapabilityError) as exc:
        await service._validate_deployment_broker_capability(
            {"version_id": 7, "runtime_override": {}, "subscription_bindings": []}
        )

    assert exc.value.code == "broker_asset_class_not_supported"


@pytest.mark.asyncio
async def test_alpaca_accepts_explicit_stock_spec(monkeypatch) -> None:
    async def provider():
        return "alpaca_paper", ALPACA_CAPABILITIES

    service = StrategySpecService(broker_capability_provider=provider)

    async def get_bundle(_version_id: int):
        return SimpleNamespace(normalized_spec={"contract": {"secType": "STK"}})

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    await service._validate_deployment_broker_capability(
        {"version_id": 8, "runtime_override": {}, "subscription_bindings": []}
    )


@pytest.mark.asyncio
async def test_alpaca_rejects_spec_without_asset_declaration(monkeypatch) -> None:
    async def provider():
        return "alpaca_paper", ALPACA_CAPABILITIES

    service = StrategySpecService(broker_capability_provider=provider)

    async def get_bundle(_version_id: int):
        return SimpleNamespace(normalized_spec={"symbol": "AAPL"})

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    with pytest.raises(ValueError, match="asset class is required"):
        await service._validate_deployment_broker_capability(
            {"version_id": 9, "runtime_override": {}, "subscription_bindings": []}
        )
