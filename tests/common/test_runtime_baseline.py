from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.runtime_baseline import (
    build_backtest_runtime_baseline_artifact,
    build_simulation_runtime_baseline_artifact,
)
from ati_shared_sdk.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecCompatibilityReport,
    StrategySpecDocument,
    StrategySpecMetadata,
    StrategySpecReleaseMetadata,
)
from src.strategy_spec_service.service import StrategySpecService


def test_build_backtest_runtime_baseline_artifact_maps_drift_metrics() -> None:
    artifact = build_backtest_runtime_baseline_artifact(
        {
            "workflow": {"workflowId": "wf-1", "workflowVersion": 4, "specHash": "hash-1"},
            "window": {"startTime": "2026-06-01T00:00:00Z", "endTime": "2026-06-10T00:00:00Z"},
            "universe": {"symbols": ["MNQ"], "timeframe": "5m"},
            "execution": {
                "totalPnl": 1280.5,
                "maxDrawdown": 210.0,
                "maxDrawdownPct": 0.042,
                "slippage": 2,
                "commission": 31.0,
            },
            "trades": {"total": 12, "tradesPerYear": 400.2, "winRate": 0.58, "profitFactor": 1.7},
            "request": {"execution": {"slippageModel": {"ticks": 2}}},
            "generatedAt": "2026-06-10T01:00:00Z",
        },
        run_id="bt-1",
    )

    assert artifact["sourceType"] == "backtest"
    assert artifact["sourceId"] == "bt-1"
    assert artifact["workflowId"] == "wf-1"
    assert artifact["baseline"] == {
        "tradeCount": 12,
        "signalFrequency": 400.2,
        "winRate": 0.58,
        "profitFactor": 1.7,
        "maxDrawdown": 210,
        "maxDrawdownPct": 0.042,
        "totalPnl": 1280.5,
        "netPnl": 1280.5,
        "assumedSlippage": 2,
        "commission": 31,
        "specHash": "hash-1",
    }


def test_build_simulation_runtime_baseline_artifact_maps_signal_metrics() -> None:
    artifact = build_simulation_runtime_baseline_artifact(
        {
            "workflow": {"workflowId": "wf-1", "workflowVersion": 5},
            "window": {"symbols": ["MNQ"], "timeframes": ["5m"]},
            "signalDiagnostics": {
                "metrics": {
                    "signalCount": 9,
                    "avgSignalsPerDay": 1.8,
                    "targetSignalsPerDay": 2.0,
                    "trendFlipRate": 0.12,
                }
            },
            "orderDiagnostics": {"avgExpectedSlippage": 0.75, "orderEvents": 9},
            "generatedAt": "2026-06-10T01:00:00Z",
        },
        run_id="sim-1",
    )

    assert artifact["sourceType"] == "simulation"
    assert artifact["baseline"]["tradeCount"] == 9
    assert artifact["baseline"]["signalFrequency"] == 1.8
    assert artifact["baseline"]["assumedSlippage"] == 0.75


def test_bundle_hydrates_runtime_baseline_from_manifest_metrics_spec() -> None:
    spec = StrategySpecDocument(
        metadata=StrategySpecMetadata(workflowId="wf-1", name="Workflow 1")
    )
    release = StrategySpecReleaseMetadata(
        packageKey="pkg",
        versionLabel="v1",
        specHash=spec.spec_hash or "hash",
        compilerVersion="test",
        exportedAt="2026-06-10T01:00:00Z",
        exportedBy="test",
    )

    bundle = StrategyPackageBundle(
        manifest=StrategyPackageManifest(
            metricsSpec={
                "runtimeBaseline": {
                    "sourceType": "backtest",
                    "sourceId": "bt-1",
                    "baseline": {"tradeCount": 3},
                }
            }
        ),
        normalizedSpec=spec,
        releaseMetadata=release,
        compatibilityReports=[
            StrategySpecCompatibilityReport(
                runtimeFamily="test",
                runtimeVersion="1",
                compatible=True,
            )
        ],
    )

    assert bundle.runtime_baseline is not None
    assert bundle.runtime_baseline.source_type == "backtest"
    assert bundle.runtime_baseline.baseline["tradeCount"] == 3


def test_strategy_package_bundle_rejects_source_workspace_id_metadata() -> None:
    with pytest.raises(ValidationError) as exc_info:
        StrategyPackageBundle.model_validate(
            {
                "manifest": {"metadata": {"workflowId": "wf-1"}},
                "normalizedSpec": {
                    "metadata": {
                        "workflowId": "wf-1",
                        "sourceWorkspaceId": None,
                        "name": "Workflow 1",
                    },
                },
                "releaseMetadata": {
                    "packageKey": "pkg",
                    "versionLabel": "v1",
                    "specHash": "hash",
                    "compilerVersion": "test",
                    "exportedAt": "2026-06-10T01:00:00Z",
                    "exportedBy": "test",
                },
            }
        )

    assert "normalizedSpec.metadata.sourceWorkspaceId" in str(exc_info.value)


@pytest.mark.asyncio
async def test_spec_service_saves_bundle_runtime_baseline_to_deployment_baseline() -> None:
    class BaselineRepository:
        def __init__(self) -> None:
            self.payload = None

        async def save_baseline(self, payload):
            self.payload = payload
            return payload

    baseline_repository = BaselineRepository()
    service = StrategySpecService(
        repository=None,
        runtime_evaluation_repository=baseline_repository,  # type: ignore[arg-type]
    )
    artifact = SimpleNamespace(
        source_type="simulation",
        source_id="sim-1",
        workflow_id="wf-1",
        baseline={"tradeCount": 8, "signalFrequency": 1.5},
    )
    bundle = SimpleNamespace(
        runtime_baseline=artifact,
        normalized_spec=SimpleNamespace(metadata=SimpleNamespace(workflow_id="wf-1")),
    )

    await service._save_deployment_runtime_baseline_from_bundle(  # type: ignore[arg-type]
        {"deployment_id": 11, "package_id": 2, "version_id": 3},
        bundle,
    )

    assert baseline_repository.payload["deployment_id"] == 11
    assert baseline_repository.payload["source_id"] == "simulation:sim-1"
    assert baseline_repository.payload["baseline"]["tradeCount"] == 8
    assert baseline_repository.payload["baseline"]["sourceType"] == "simulation"
