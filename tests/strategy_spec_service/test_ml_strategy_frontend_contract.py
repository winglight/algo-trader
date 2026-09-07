from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_ml_strategy_detail_uses_real_paper_metrics_and_structured_lineage() -> None:
    source = (
        ROOT / "frontend/src/components/modals/MlSpecStrategyDetailModal.tsx"
    ).read_text(encoding="utf-8")

    assert "performance.realizedPnl" in source
    assert "performance.netPnl" in source
    assert "performance.ordersTotal" in source
    assert "shadowMetrics.ordersRequested" in source
    assert "shadowMetrics.ordersSubmitted" in source
    assert "<strong>0</strong>" not in source

    upstream = source[source.index("UPSTREAM STRATEGY") : source.index("VERIFIED ARTIFACTS")]
    assert "overview.upstreamStrategy.strategyId" in upstream
    assert "overview.upstreamStrategy.version" in upstream
    assert "overview.upstreamStrategy.specHash" in upstream
    assert "JSON.stringify(overview.upstreamStrategy" not in upstream


def test_ml_strategy_detail_keeps_six_dedicated_operational_sections() -> None:
    source = (
        ROOT / "frontend/src/components/modals/MlSpecStrategyDetailModal.tsx"
    ).read_text(encoding="utf-8")

    for section in (
        "Overview",
        "Runtime status",
        "Performance",
        "ML decisions",
        "Logs",
        "Package & lineage",
    ):
        assert section in source
    assert "fetchMlSpecDeploymentOverview" in source
    assert "fetchSpecDeploymentPerformance" in source
    assert "fetchSpecRuntimeEvents" in source
    assert "fetchSpecRuntimeLogGroups" in source


def test_ml_strategy_detail_refresh_is_event_driven_without_polling() -> None:
    source = (
        ROOT / "frontend/src/components/modals/MlSpecStrategyDetailModal.tsx"
    ).read_text(encoding="utf-8")

    assert "subscribeWebSocket" in source
    assert "strategy_spec.runtime.deployment.${deploymentId}" in source
    assert "action: 'subscribe'" in source
    assert "action: 'unsubscribe'" in source
    assert "subscription.dispose()" in source
    assert "setInterval" not in source
