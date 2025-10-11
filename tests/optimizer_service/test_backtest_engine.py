from __future__ import annotations

import itertools

import pytest

from src.optimizer_service.backtest import BacktestDataset, GridSearchBacktestEngine
from src.optimizer_service.models import OptimizerTaskDefinition


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def dataset() -> BacktestDataset:
    prices = [100.0, 101.5, 102.2, 101.0, 102.8, 104.1, 103.2, 105.7, 107.4, 108.6, 110.2, 111.5]
    return BacktestDataset(symbol="TEST", prices=prices)


@pytest.mark.anyio
async def test_grid_search_engine_selects_best_combo(dataset: BacktestDataset) -> None:
    engine = GridSearchBacktestEngine({"mean-reversion": dataset})
    parameter_space = {"window": [2, 3, 4], "threshold": [0.01, 0.02]}
    task = OptimizerTaskDefinition(
        job_id="job-1",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    combos = [dict(zip(parameter_space.keys(), values)) for values in itertools.product(*parameter_space.values())]
    expected = []
    for combo in combos:
        run = engine.run_backtest("mean-reversion", combo)
        expected.append((run, run.metrics["sharpe_ratio"]))
    best_run, _ = max(expected, key=lambda item: item[1])

    assert result.samples == len(combos)
    assert result.best_parameters == best_run.parameters
    assert result.metrics["objective"] == "sharpe"
    assert len(result.metrics["evaluations"]) == len(combos)


@pytest.mark.anyio
async def test_grid_search_engine_supports_minimization_objective(dataset: BacktestDataset) -> None:
    engine = GridSearchBacktestEngine({"momentum": dataset})
    parameter_space = {"window": [2, 3, 4], "threshold": [0.0, 0.01]}
    task = OptimizerTaskDefinition(
        job_id="job-2",
        strategy_id="momentum",
        objective="max_drawdown",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task)

    combos = [dict(zip(parameter_space.keys(), values)) for values in itertools.product(*parameter_space.values())]
    expected = []
    for combo in combos:
        run = engine.run_backtest("momentum", combo)
        expected.append((run, run.metrics["max_drawdown"]))
    best_run, best_score = min(expected, key=lambda item: item[1])

    assert result.samples == len(combos)
    assert result.best_parameters == best_run.parameters
    assert pytest.approx(result.metrics["best_score"], rel=1e-6) == best_score
    assert result.metrics["objective"] == "max_drawdown"
