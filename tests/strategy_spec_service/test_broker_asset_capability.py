from __future__ import annotations

from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.broker.errors import BrokerCapabilityError
from src.strategy_spec_service.schemas import StrategySpecCloudWorkflowImportRequest
from src.strategy_spec_service.service import (
    BrokerCompatibilityAcknowledgementRequired,
    StrategySpecService,
)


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
async def test_adapter_allows_legacy_spec_without_asset_declaration(monkeypatch) -> None:
    async def provider():
        return "alpaca_paper", ALPACA_CAPABILITIES

    service = StrategySpecService(broker_capability_provider=provider)

    async def get_bundle(_version_id: int):
        return SimpleNamespace(normalized_spec={"symbol": "AAPL"})

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    await service._validate_deployment_broker_capability(
        {"version_id": 9, "runtime_override": {}, "subscription_bindings": []}
    )


def test_simulated_adapter_keeps_unsupported_workflow_symbols_unchanged() -> None:
    compatibility = StrategySpecService._build_broker_compatibility(
        adapter_id="sim",
        capabilities={
            "environment": "SIMULATED",
            "asset_classes": ["STK"],
            "default_asset_class": "STK",
            "symbol_examples": {"STK": ["AAPL"]},
        },
        requested_asset_classes=["FUT"],
        requested_symbols=["MNQ"],
    )

    assert compatibility.compatible is True
    assert compatibility.requires_symbol_change is False
    assert compatibility.requested_symbols == ["MNQ"]


def test_ib_compatible_workflow_does_not_require_symbol_change() -> None:
    compatibility = StrategySpecService._build_broker_compatibility(
        adapter_id="ibkr_paper",
        capabilities={
            "environment": "PAPER",
            "asset_classes": ["STK", "FUT"],
            "default_asset_class": "FUT",
            "symbol_examples": {"FUT": ["MNQ"], "STK": ["AAPL"]},
        },
        requested_asset_classes=["FUT"],
        requested_symbols=["MNQ"],
    )

    assert compatibility.compatible is True
    assert compatibility.requires_symbol_change is False
    assert compatibility.recommended_symbols == []


def test_stock_only_adapter_recommends_manifest_symbols_for_future_workflow() -> None:
    compatibility = StrategySpecService._build_broker_compatibility(
        adapter_id="future_stock_adapter",
        capabilities={
            "environment": "PAPER",
            "asset_classes": ["STK", "ETF"],
            "default_asset_class": "STK",
            "symbol_examples": {
                "STK": ["AAPL", "TSLA", "NVDA"],
                "ETF": ["SPY"],
            },
        },
        requested_asset_classes=["FUT"],
        requested_symbols=["MNQ"],
    )

    assert compatibility.compatible is False
    assert compatibility.requires_symbol_change is True
    assert compatibility.default_asset_class == "STK"
    assert compatibility.recommended_symbols == ["AAPL", "TSLA", "NVDA"]


@pytest.mark.asyncio
async def test_cloud_import_requires_dynamic_adapter_compatibility_acknowledgement() -> None:
    async def provider():
        return (
            "stock_only_adapter",
            {
                "environment": "PAPER",
                "asset_classes": ["STK"],
                "default_asset_class": "STK",
                "symbol_examples": {"STK": ["AAPL", "TSLA", "NVDA"]},
            },
        )

    service = StrategySpecService(broker_capability_provider=provider)

    async def fetch_json(_client, url, *, error_prefix):  # type: ignore[no-untyped-def]
        if "/strategy-studio/spec?" in url:
            return {
                "metadata": {"workflowId": "smc", "name": "SMC"},
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "bars-mnq-5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "metadata": {"assetClass": "FUT"},
                        }
                    ]
                },
            }
        return {
            "workflow": {
                "workflowId": "smc",
                "name": "SMC Generic State Machine",
            },
            "activeVersionNumber": 1,
        }

    async def runtime_baseline(**_kwargs):  # type: ignore[no-untyped-def]
        return None

    service._fetch_json = fetch_json  # type: ignore[method-assign]
    service._fetch_remote_workflow_runtime_baseline = runtime_baseline  # type: ignore[method-assign]
    service._cloud_authorization_headers_for_request = (  # type: ignore[method-assign]
        lambda _headers: {"authorization": "Bearer test"}
    )

    with pytest.raises(BrokerCompatibilityAcknowledgementRequired) as exc:
        await service.import_cloud_workflow(
            StrategySpecCloudWorkflowImportRequest(workflowId="smc"),
            cloud_base_url="http://cloud-gateway:8200",
            cloud_request_headers={"authorization": "Bearer test"},
        )

    assert exc.value.compatibility.adapter_id == "stock_only_adapter"
    assert exc.value.compatibility.requested_asset_classes == ["FUT"]
    assert exc.value.compatibility.recommended_symbols == ["AAPL", "TSLA", "NVDA"]
