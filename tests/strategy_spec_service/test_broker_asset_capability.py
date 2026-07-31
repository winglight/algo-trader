from __future__ import annotations

from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.broker.errors import BrokerCapabilityError
from src.strategy_spec_service.schemas import (
    StrategySpecCloudWorkflowImportRequest,
    StrategySpecImportResponse,
    StrategySpecImportSummary,
)
from src.strategy_spec_service.service import StrategySpecService


ALPACA_CAPABILITIES = {
    "asset_classes": ["STK", "ETF"],
    "order_types": ["MKT", "LMT", "STP", "STP LMT"],
    "time_in_force": ["DAY", "GTC"],
}


def _bundle_with_primary_symbol(symbol: str):
    return SimpleNamespace(
        normalized_spec=SimpleNamespace(
            data_subscription_spec=SimpleNamespace(
                subscriptions=[SimpleNamespace(symbol=symbol)]
            )
        ),
        manifest=SimpleNamespace(universe_spec={}),
    )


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
    bundle = _bundle_with_primary_symbol("MNQ")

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
        return _bundle_with_primary_symbol("MNQ")

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    await service._validate_deployment_broker_capability(
        {
            "version_id": 8,
            "symbol_override": "AAPL",
            "runtime_override": {},
            "subscription_bindings": [],
        }
    )


@pytest.mark.asyncio
async def test_adapter_infers_stock_from_deployment_symbol(monkeypatch) -> None:
    async def provider():
        return "alpaca_paper", ALPACA_CAPABILITIES

    service = StrategySpecService(broker_capability_provider=provider)

    async def get_bundle(_version_id: int):
        return _bundle_with_primary_symbol("AAPL")

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    await service._validate_deployment_broker_capability(
        {"version_id": 9, "runtime_override": {}, "subscription_bindings": []}
    )


@pytest.mark.asyncio
async def test_non_option_workflow_family_does_not_conflict_with_future_symbol(
    monkeypatch,
) -> None:
    async def provider():
        return "ibkr_paper", {
            "environment": "PAPER",
            "asset_classes": ["FUT", "STK"],
        }

    service = StrategySpecService(broker_capability_provider=provider)

    async def get_bundle(_version_id: int):
        return _bundle_with_primary_symbol("AAPL")

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    await service._validate_deployment_broker_capability(
        {
            "version_id": 10,
            "symbol_override": "MNQ",
            "runtime_override": {
                "workflowConfig": {"assetFamily": "NON_OPTION"},
            },
            "subscription_bindings": [
                {
                    "symbol": "MNQ",
                    "metadata": {"assetClass": "NON_OPTION"},
                }
            ],
        }
    )


@pytest.mark.asyncio
async def test_future_only_adapter_rejects_stock_deployment_symbol(monkeypatch) -> None:
    async def provider():
        return "future_only", {
            "environment": "PAPER",
            "asset_classes": ["FUT"],
        }

    service = StrategySpecService(broker_capability_provider=provider)

    async def get_bundle(_version_id: int):
        return _bundle_with_primary_symbol("MNQ")

    monkeypatch.setattr(service, "_get_version_bundle_or_raise", get_bundle)

    with pytest.raises(BrokerCapabilityError) as exc:
        await service._validate_deployment_broker_capability(
            {"version_id": 11, "symbol_override": "AAPL"}
        )

    assert exc.value.details["requested_asset_class"] == "STK"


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
async def test_cloud_import_does_not_block_on_adapter_incompatibility(monkeypatch) -> None:
    async def provider():
        raise AssertionError("adapter compatibility must not gate cloud import")

    repository = SimpleNamespace(get_package_by_key=lambda _key: None)
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        broker_capability_provider=provider,
    )

    async def fetch_json(_client, url, *, error_prefix):  # type: ignore[no-untyped-def]
        if "/strategy-studio/spec?" in url:
            return {
                "metadata": {"workflowId": "smc", "name": "SMC"},
                "dataSubscriptionSpec": {
                    "subscriptions": [{
                        "subscriptionId": "bars-mnq-5m",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "5m",
                        "metadata": {"assetClass": "FUT"},
                    }]
                },
            }
        return {
            "workflow": {"workflowId": "smc", "name": "SMC"},
            "activeVersionNumber": 1,
        }

    async def runtime_baseline(**_kwargs):  # type: ignore[no-untyped-def]
        return None

    async def import_bundle(_request, **_kwargs):  # type: ignore[no-untyped-def]
        return StrategySpecImportResponse(
            ok=True,
            accepted=True,
            summary=StrategySpecImportSummary(
                packageKey="smc-v1",
                versionLabel="v1",
                schemaVersion="spec.v2",
                specHash="test-spec-hash",
                compatibilityReportCount=0,
            ),
        )

    expected = SimpleNamespace(ok=True)

    async def build_response(**_kwargs):  # type: ignore[no-untyped-def]
        return expected

    async def package_missing(_key):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(repository, "get_package_by_key", package_missing)
    monkeypatch.setattr(service, "_fetch_json", fetch_json)
    monkeypatch.setattr(service, "_fetch_remote_workflow_runtime_baseline", runtime_baseline)
    monkeypatch.setattr(
        service,
        "_cloud_authorization_headers_for_request",
        lambda _headers: {"authorization": "Bearer test"},
    )
    monkeypatch.setattr(service, "import_bundle", import_bundle)
    monkeypatch.setattr(service, "_build_bundle_save_response", build_response)

    response = await service.import_cloud_workflow(
        StrategySpecCloudWorkflowImportRequest(workflowId="smc"),
        cloud_base_url="http://cloud-gateway:8200",
        cloud_request_headers={"authorization": "Bearer test"},
    )

    assert response is expected
