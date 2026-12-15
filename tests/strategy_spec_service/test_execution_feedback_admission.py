"""Actual Trading services/routes reject native-research-only fill feedback."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.schemas import StrategySpecDocument, compute_strategy_spec_hash
from src.strategy_spec_service.api import router
from src.strategy_spec_service.schemas import StrategySpecCreateFromSpecRequest
from src.strategy_spec_service.service import StrategySpecService


class Repository:
    def __init__(self):
        self.bundle = None
        self.import_bundle = AsyncMock()
        self.update_deployment_status = AsyncMock()
        self.update_deployment = AsyncMock()
        self.create_deployment = AsyncMock()

    async def get_package(self, package_id):
        return {"id": package_id}

    async def get_version(self, version_id):
        return {"id": version_id, "package_id": 7}

    async def get_version_bundle(self, version_id):
        return self.bundle

    async def get_deployment(self, deployment_id):
        return {"deployment_id": deployment_id, "package_id": 7, "version_id": 11,
                "deployment_version": 1, "status": "stopped", "runtime_profile_key": "default",
                "runtime_override": {}, "runtime_state": {}, "subscription_bindings": []}


@pytest.fixture
def setup():
    repo = Repository()
    service = StrategySpecService(repository=repo, require_bundle_signature=False)
    spec = StrategySpecDocument.model_validate({
        "metadata": {"workflowId": "feedback-test", "name": "Feedback test"},
        "stageGraphSpec": {"nodes": [], "edges": []},
    })
    request = StrategySpecCreateFromSpecRequest(
        packageKey="feedback-test", versionLabel="v1", name="Feedback test", normalizedSpec=spec)
    repo.bundle = service._build_bundle_from_spec(request)
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(router)
    return repo, service, request, TestClient(app)


def with_feedback(bundle, *, carrier="spec", enabled=True):
    payload = bundle.model_dump(by_alias=True, mode="json")
    node = {"nodeId": "fills", "type": "source.execution_feedback", "title": "Applied fills",
            "enabled": enabled, "outputObjectType": "feature_set", "config": {}}
    if carrier == "spec":
        payload["normalizedSpec"]["stageGraphSpec"]["nodes"] = [node]
        payload["normalizedSpec"]["specHash"] = None
        spec = StrategySpecDocument.model_validate(payload["normalizedSpec"])
        digest = compute_strategy_spec_hash(spec)
        payload["normalizedSpec"]["specHash"] = digest
        payload["releaseMetadata"]["specHash"] = digest
    else:
        payload["manifest"]["signalGraph"] = {"nodes": [node], "edges": []}
    payload["releaseMetadata"]["signature"] = None
    return type(bundle).model_validate(payload)


@pytest.mark.parametrize("carrier,enabled", [("spec", True), ("spec", False), ("manifest", True)])
@pytest.mark.parametrize("transfer", ["json", "file"])
def test_real_import_route_rejects_even_signed_compatible_or_disabled_package(setup, carrier, enabled, transfer):
    repo, service, request, client = setup
    bundle = service._sign_bundle(with_feedback(repo.bundle, carrier=carrier, enabled=enabled))
    assert bundle.compatibility_reports[0].compatible is True
    assert bundle.release_metadata.signature is not None
    payload = bundle.model_dump(by_alias=True, mode="json")
    result = (client.post("/spec/packages/import", json={"bundle": payload}) if transfer == "json"
              else client.post("/spec/packages/import", files={"file": ("strategy.json", json.dumps(payload), "application/json")}))
    assert result.status_code == 200
    assert result.json()["accepted"] is False
    assert any("execution_feedback_trading_unsupported" in issue["message"] for issue in result.json()["issues"])
    repo.import_bundle.assert_not_awaited()


def test_old_package_still_imports_with_compatible_report(setup):
    repo, _, _, client = setup
    result = client.post("/spec/packages/import", json={"bundle": repo.bundle.model_dump(by_alias=True, mode="json")})
    assert result.status_code == 200
    assert result.json()["accepted"] is True
    repo.import_bundle.assert_awaited_once()


def test_crypto_spec_can_be_installed_without_admitting_strategy_execution(setup):
    repo, service, request, client = setup
    payload = request.normalized_spec.model_dump(by_alias=True, mode="json")
    payload["dataSubscriptionSpec"]["subscriptions"] = [{
        "subscriptionId": "btc-6h", "symbol": "BTC-USDC", "stream": "bars", "timeframe": "6h",
        "metadata": {"instrumentId": "crypto_spot.BTC-USDC"},
    }]
    payload["cryptoMarket"] = {
        "schemaVersion": "crypto-market.v1",
        "marketDataInstrumentId": "crypto_spot.BTC-USDC",
        "nativeInstrumentId": "BTC-USDC",
        "quantityUnit": "BASE",
        "fixedQuantity": "0.01234567",
        "instrument": {
            "schemaVersion": "instrument.v1", "instrumentId": "crypto-spot:BTC-USDC:OKX",
            "assetClass": "CRYPTO_SPOT", "displaySymbol": "BTC/USDC", "venue": "OKX",
            "baseCurrency": "BTC", "quoteCurrency": "USDC", "settlementCurrency": "USDC",
            "contractMultiplier": "1", "tickSize": "0.1", "quantityStep": "0.00000001",
            "minimumQuantity": "0.00001", "tradingCalendarId": "CRYPTO_24X7",
            "valuationPolicyId": "spot.cash.v1", "metadataVersion": 1,
        },
    }
    request = request.model_copy(update={"normalized_spec": StrategySpecDocument.model_validate(payload)})
    bundle = service._build_bundle_from_spec(request)
    result = client.post("/spec/packages/import", json={"bundle": bundle.model_dump(by_alias=True, mode="json")})
    assert result.status_code == 200
    assert result.json()["accepted"] is True
    assert bundle.compatibility_reports[0].compatible is False
    assert bundle.normalized_spec.crypto_market.fixed_quantity == "0.01234567"
    repo.import_bundle.assert_awaited_once()

    repo.bundle = bundle
    result = client.post("/spec/deployments", json={"packageId": 7, "versionId": 11})
    assert result.status_code == 400
    assert "crypto_strategy_requires_an_executable_signal_graph" in result.json()["detail"]
    repo.create_deployment.assert_not_awaited()


def test_signed_executable_builder_and_from_spec_route_fail_closed(setup):
    repo, service, request, client = setup
    spec = with_feedback(repo.bundle).normalized_spec
    request = request.model_copy(update={"normalized_spec": spec})
    with pytest.raises(ValueError, match="execution_feedback_trading_unsupported"):
        service._build_bundle_from_spec(request)
    result = client.post("/spec/packages/from-spec", json=request.model_dump(by_alias=True, mode="json"))
    assert result.status_code == 400
    assert "execution_feedback_trading_unsupported" in result.json()["detail"]
    repo.import_bundle.assert_not_awaited()


@pytest.mark.parametrize("method,path,payload", [
    ("POST", "/spec/deployments", {"packageId": 7, "versionId": 11}),
    ("POST", "/spec/deployments/3/start", None),
    ("PUT", "/spec/deployments/3", {"versionId": 11}),
])
def test_stored_feedback_package_cannot_create_start_or_update_deployment(setup, method, path, payload):
    repo, service, _, client = setup
    repo.bundle = with_feedback(repo.bundle)
    service._ensure_startup_bootstrap_task = AsyncMock()
    service._require_agent_provider_ready = AsyncMock()
    result = client.request(method, path, json=payload)
    assert result.status_code == 400, result.text
    assert "execution_feedback_trading_unsupported" in result.json()["detail"]
    repo.create_deployment.assert_not_awaited()
    repo.update_deployment.assert_not_awaited()
    repo.update_deployment_status.assert_not_awaited()
    service._ensure_startup_bootstrap_task.assert_not_awaited()
    service._require_agent_provider_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_runtime_rejects_before_subscriptions_or_projection(setup):
    repo, service, _, _ = setup
    repo.bundle = with_feedback(repo.bundle)
    service._ensure_runtime_projection = AsyncMock()
    service._ensure_market_data_subscriptions = AsyncMock()
    with pytest.raises(ValueError, match="execution_feedback_trading_unsupported"):
        await service._run_deployment_once(3)
    service._ensure_runtime_projection.assert_not_awaited()
    service._ensure_market_data_subscriptions.assert_not_awaited()
    with pytest.raises(ValueError, match="execution_feedback_trading_unsupported"):
        service._build_workflow_definition(repo.bundle, {})


def test_local_report_capability_does_not_claim_feedback_support(setup):
    from src.strategy_spec_service.combination_engine import LocalCombinationReplayEngine
    from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
    from unittest.mock import Mock
    repo, service, _, _ = setup
    builder = Mock(side_effect=AssertionError("report must reject before building a live workflow"))
    engine = LocalCombinationReplayEngine(workflow_builder=builder, market_data_client_provider=lambda: object(), kernel=object())
    bundle = with_feedback(repo.bundle)
    capability = engine.capability(bundle, {})
    assert capability.available is False
    assert capability.reason == "REPORT_EXECUTION_FEEDBACK_UNSUPPORTED"
    with pytest.raises(ReportInputsUnavailable, match="REPORT_EXECUTION_FEEDBACK_UNSUPPORTED"):
        engine._workflow(bundle)
    builder.assert_not_called()


@pytest.mark.asyncio
async def test_restart_does_not_resume_or_monitor_stored_feedback_deployment(setup):
    repo, service, _, _ = setup
    repo.bundle = with_feedback(repo.bundle)
    row = await repo.get_deployment(3)
    row.update(status="starting", deployment_type="SCREENER_ONE_SHOT", one_shot_state="IN_POSITION")
    repo.list_deployments = AsyncMock(return_value=[row])
    service._ensure_startup_bootstrap_task = AsyncMock()
    from unittest.mock import Mock
    service._ensure_one_shot_monitor = Mock()
    await service.resume_running_deployments()
    repo.update_deployment_status.assert_not_awaited()
    service._ensure_startup_bootstrap_task.assert_not_awaited()
    service._ensure_one_shot_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_old_deployment_still_resumes_via_existing_bootstrap(setup):
    repo, service, _, _ = setup
    row = await repo.get_deployment(3)
    row["status"] = "starting"
    repo.list_deployments = AsyncMock(return_value=[row])
    repo.update_deployment_status.return_value = {**row, "status": "running"}
    service._ensure_startup_bootstrap_task = AsyncMock()
    await service.resume_running_deployments()
    repo.update_deployment_status.assert_awaited_once_with(3, status="running")
    service._ensure_startup_bootstrap_task.assert_awaited_once_with(3)
