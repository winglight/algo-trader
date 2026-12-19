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
@pytest.mark.parametrize('native_metadata', [None, {'environment':'LIVE'}, {'asset_classes':['STK']}])
async def test_startup_does_not_gate_strategy_on_native_connection_metadata(monkeypatch,native_metadata):
    from unittest.mock import AsyncMock
    repository=SimpleNamespace(get_deployment=AsyncMock(return_value={'deployment_id':1,'version_id':7,'status':'running'}),
                               update_deployment_runtime=AsyncMock())
    provider=AsyncMock(side_effect=ConnectionError('Native metadata unavailable')) if native_metadata is None else AsyncMock(return_value=('native',native_metadata))
    service=StrategySpecService(repository=repository,broker_capability_provider=provider)
    service._require_trading_execution_capabilities=lambda *_:None
    service._build_subscription_bindings=lambda *_:[]
    for name in ('_get_version_bundle_or_raise','_require_agent_provider_ready','_validate_ml_runtime_readiness',
        '_register_risk_spec_runtime','_notify_risk_spec_runtime_reload','_sync_history_cache_targets',
        '_ensure_workflow_history_coverage','_ensure_runtime_task','_wait_for_startup_history_ready',
        '_run_deployment_once','_signal_deployment_for_bar_wakeup','_publish_runtime_update'):
        monkeypatch.setattr(service,name,AsyncMock())
    service._start_market_data_subscriptions=AsyncMock(return_value=repository.get_deployment.return_value)
    await service._run_deployment_startup_bootstrap(1)
    service._signal_deployment_for_bar_wakeup.assert_awaited_once_with(1)
    service._run_deployment_once.assert_not_awaited()
    provider.assert_not_awaited()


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
