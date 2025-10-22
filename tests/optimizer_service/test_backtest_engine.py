from __future__ import annotations

import pytest

from src.optimizer_service.backtest import (
    BacktestDataset,
    GridSearchBacktestEngine,
    _dataset_granularity_minutes,
)
from src.optimizer_service.streaming_sink import load_streamed_combinations
from src.optimizer_service.models import OptimizerParameterSpace, OptimizerTaskDefinition


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def dataset() -> BacktestDataset:
    prices = [100.0, 101.5, 102.2, 101.0, 102.8, 104.1, 103.2, 105.7, 107.4, 108.6, 110.2, 111.5]
    return BacktestDataset(symbol="TEST", prices=prices, frequency="1m")


@pytest.mark.anyio
async def test_grid_search_engine_selects_best_combo(dataset: BacktestDataset) -> None:
    engine = GridSearchBacktestEngine({"mean-reversion": dataset})
    parameter_space = OptimizerParameterSpace(
        base={"window": [2, 3, 4], "threshold": [0.01, 0.02]},
        features={},
    )
    task = OptimizerTaskDefinition(
        id="101",
        legacy_job_id="job-1",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    combos = [combo.parameters for combo in parameter_space.iter_combinations()]
    expected = []
    for combo in combos:
        run = engine.run_backtest("mean-reversion", combo)
        expected.append((run, run.metrics["sharpe_ratio"]))
    best_run, _ = max(expected, key=lambda item: item[1])

    assert result.samples == len(combos)
    assert result.best_parameters == best_run.parameters
    assert result.metrics["objective"] == "sharpe"
    assert result.metrics["combination_count"] == len(combos)
    assert "evaluations" not in result.metrics
    assert "combinations" not in result.metrics
    assert result.metrics["success_count"] == len(combos)
    assert result.metrics["failure_count"] == 0
    stats = result.metrics["score_statistics"]
    assert pytest.approx(stats.get("count", 0.0)) == len(combos)
    combinations_uri = result.metrics["combinations_uri"]
    combinations = load_streamed_combinations(combinations_uri)
    assert len(combinations) == len(combos)
    assert combinations[0]["metrics"]["evaluation_mode"] == "vectorized"
    horizon_stats = result.metrics["horizon_statistics"]
    assert set(horizon_stats) == {"5m", "10m", "30m", "1h", "2h"}
    first_horizon = combinations[0]["metrics"]["horizon_statistics"]["5m"]
    assert "hit_rate" in first_horizon
    assert "sharpe_ratio" in first_horizon
    assert "max_drawdown" in first_horizon
    assert "return" in result.metrics["rankings"]["horizon"]["5m"]
    aggregates = result.metrics["horizon_aggregates"]
    assert "5m" in aggregates
    assert pytest.approx(aggregates["5m"]["samples"]) == len(combos)


@pytest.mark.anyio
async def test_grid_search_engine_derives_thresholds_from_dom_fields(
    dataset: BacktestDataset,
) -> None:
    engine = GridSearchBacktestEngine({"mean-reversion": dataset})
    parameter_space = OptimizerParameterSpace(
        base={"window": [3]},
        features={
            "low": {"long_thresholds": [0.02], "short_thresholds": [-0.02]},
            "high": {"long_thresholds": [0.08], "short_thresholds": [-0.08]},
        },
    )
    task = OptimizerTaskDefinition(
        id="101-thresholds",
        legacy_job_id="job-thresholds",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    combinations = load_streamed_combinations(result.metrics["combinations_uri"])
    assert len(combinations) == 2
    threshold_by_feature = {
        combo.get("feature"): combo["metrics"].get("threshold", 0.0)
        for combo in combinations
    }
    assert threshold_by_feature["low"] == pytest.approx(0.02)
    assert threshold_by_feature["high"] == pytest.approx(0.08)

    total_return_by_feature = {
        combo.get("feature"): combo["metrics"].get("total_return", 0.0)
        for combo in combinations
    }
    assert abs(
        total_return_by_feature["low"] - total_return_by_feature["high"]
    ) > 1e-6

    evaluation_thresholds = {
        entry["parameters"].get("feature"): entry["metrics"].get("threshold", 0.0)
        for entry in combinations
    }
    assert evaluation_thresholds["low"] == pytest.approx(0.02)
    assert evaluation_thresholds["high"] == pytest.approx(0.08)


@pytest.mark.anyio
async def test_grid_search_engine_supports_minimization_objective(dataset: BacktestDataset) -> None:
    engine = GridSearchBacktestEngine({"momentum": dataset})
    parameter_space = OptimizerParameterSpace(
        base={"window": [2, 3, 4], "threshold": [0.0, 0.01]},
        features={},
    )
    task = OptimizerTaskDefinition(
        id="102",
        legacy_job_id="job-2",
        strategy_id="momentum",
        objective="max_drawdown",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    combos = [combo.parameters for combo in parameter_space.iter_combinations()]
    expected = []
    for combo in combos:
        run = engine.run_backtest("momentum", combo)
        expected.append((run, run.metrics["max_drawdown"]))
    best_run, best_score = min(expected, key=lambda item: item[1])

    assert result.samples == len(combos)
    assert result.best_parameters == best_run.parameters
    assert pytest.approx(result.metrics["best_score"], rel=1e-6) == best_score
    assert result.metrics["objective"] == "max_drawdown"
    combinations = load_streamed_combinations(result.metrics["combinations_uri"])
    assert combinations[0]["metrics"]["evaluation_mode"] == "vectorized"


@pytest.mark.anyio
async def test_grid_search_engine_supports_vector_signal_strategy(
    dataset: BacktestDataset,
) -> None:
    engine = GridSearchBacktestEngine({"VECTOR_SIGNAL_ENGINE": dataset})
    parameter_space = OptimizerParameterSpace(
        base={"window": [2, 3], "threshold": [0.0]},
        features={},
    )
    task = OptimizerTaskDefinition(
        id="103-vector",
        legacy_job_id="job-vector",
        strategy_id="VECTOR_SIGNAL_ENGINE",
        objective="sharpe",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    assert result.samples == parameter_space.combinations_count()
    assert result.metrics["objective"] == "sharpe"
    combinations = load_streamed_combinations(result.metrics["combinations_uri"])
    assert combinations[0]["metrics"]["evaluation_mode"] == "vectorized"


class _StubLoader:
    def __init__(self) -> None:
        self.calls = 0

    def load(
        self,
        symbol: str,
        *,
        start=None,
        end=None,
        frequency: str | None = None,
        limit: int | None = None,
    ) -> BacktestDataset:
        self.calls += 1
        prices = [100.0, 100.5, 101.0, 102.0]
        return BacktestDataset(symbol=symbol, prices=prices, frequency=frequency or "dom")


@pytest.mark.anyio
async def test_grid_search_engine_loads_dataset_via_loader() -> None:
    loader = _StubLoader()
    engine = GridSearchBacktestEngine(loader=loader)
    parameter_space = OptimizerParameterSpace(
        base={"window": [2], "threshold": [0.01]},
        features={},
    )
    task = OptimizerTaskDefinition(
        id="201",
        legacy_job_id="job-loader-1",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={"symbol": "ES", "frequency": "dom"},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    assert loader.calls == 1
    assert result.samples == 1

    task_repeat = OptimizerTaskDefinition(
        id="202",
        legacy_job_id="job-loader-2",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={"symbol": "ES", "frequency": "dom"},
        parameter_space=parameter_space,
    )

    await engine.evaluate(task_repeat)
    assert loader.calls == 1  # dataset cached per strategy


@pytest.mark.anyio
async def test_grid_search_engine_expands_feature_combinations(dataset: BacktestDataset) -> None:
    engine = GridSearchBacktestEngine({"mean-reversion": dataset})
    parameter_space = OptimizerParameterSpace(
        base={"window": [2], "threshold": [0.01, 0.02]},
        features={
            "alpha": {"leverage": [1, 2]},
            "beta": {"leverage": [3]},
        },
    )
    task = OptimizerTaskDefinition(
        id="103",
        legacy_job_id="job-3",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    combinations = list(parameter_space.iter_combinations())
    assert result.samples == len(combinations)
    assert result.metrics["combination_count"] == len(combinations)
    assert len(result.metrics["rankings"]["sharpe_ratio"]) == len(combinations)
    streamed = load_streamed_combinations(result.metrics["combinations_uri"])
    features_in_results = {entry.get("feature") for entry in streamed}
    assert features_in_results == {"alpha", "beta"}
    horizon_rankings = result.metrics["rankings"]["horizon"]
    assert set(horizon_rankings) == {"5m", "10m", "30m", "1h", "2h"}
    assert all("return" in stats and "hit_rate" in stats for stats in horizon_rankings.values())


def test_backtest_dataset_granularity_falls_back_to_explicit_value() -> None:
    dataset = BacktestDataset(
        symbol="TEST-G",
        prices=[100.0, 101.0, 102.0],
        frequency="custom",
        granularity_minutes=2.5,
    )
    dataset.validate()
    assert _dataset_granularity_minutes(dataset) == pytest.approx(2.5)
