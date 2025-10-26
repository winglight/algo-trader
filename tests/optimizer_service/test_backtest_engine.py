from __future__ import annotations

import builtins
import logging
import math
from heapq import heappush, heappushpop
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from urllib.parse import unquote, urlparse

import pytest

import src.optimizer_service.backtest as backtest_module
from src.optimizer_service.backtest import (
    BacktestDataset,
    GridSearchBacktestEngine,
    _dataset_granularity_minutes,
)
from src.optimizer_service.execution import ExecutionResult
from src.optimizer_service.config import OptimizerServiceSettings
from src.optimizer_service.streaming_sink import load_streamed_combinations
from src.optimizer_service.models import OptimizerParameterSpace, OptimizerTaskDefinition


def _gpu_runtime_available() -> bool:
    try:
        import cupy as cp  # type: ignore
    except Exception:  # pragma: no cover - optional dependency
        return False

    try:  # pragma: no cover - optional dependency
        cp.zeros(1)
    except Exception:
        return False

    return True


_REQUIRES_GPU = pytest.mark.skipif(
    not _gpu_runtime_available(),
    reason="GPU acceleration dependencies are unavailable",
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def dataset() -> BacktestDataset:
    prices = [100.0, 101.5, 102.2, 101.0, 102.8, 104.1, 103.2, 105.7, 107.4, 108.6, 110.2, 111.5]
    return BacktestDataset(symbol="TEST", prices=prices, frequency="1m")


@pytest.fixture
def engine_factory(dataset: BacktestDataset):
    def _create(*, batch_max: int | None = 128, topk_limit: int = 50) -> GridSearchBacktestEngine:
        settings = OptimizerServiceSettings(
            vector_batch_max_combinations=batch_max,
            topk_summary_limit=topk_limit,
        )
        return GridSearchBacktestEngine({"mean-reversion": dataset}, settings=settings)

    return _create


@pytest.fixture
def large_parameter_space() -> OptimizerParameterSpace:
    return OptimizerParameterSpace(
        base={"window": [2, 3, 4, 5], "threshold": [0.01, 0.02, 0.03]},
        features={
            "alpha": {"leverage": [1, 2]},
            "beta": {"leverage": [1, 2]},
        },
    )


def _uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    if parsed.scheme == "file":
        return Path(unquote(parsed.path))
    return Path(uri)


def _strip_top_entries(entries: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    return [
        {
            "index": entry.get("index"),
            "feature": entry.get("feature"),
            "parameters": entry.get("parameters"),
            "score": entry.get("score"),
        }
        for entry in entries
    ]


def _objective_prefers_lower(objective: str) -> bool:
    key = objective.lower()
    return key in {"max_drawdown", "drawdown", "volatility", "risk"}


def _select_top_entries(
    entries: Sequence[Mapping[str, object]],
    *,
    limit: int,
    prefers_lower: bool,
) -> list[Mapping[str, object]]:
    if limit <= 0:
        return []
    heap: list[tuple[float, int, float, Mapping[str, object]]] = []
    for entry in entries:
        score = float(entry.get("score", 0.0) or 0.0)
        priority = score if not prefers_lower else -score
        index = int(entry.get("index", 0) or 0)
        heap_entry = (priority, index, score, entry)
        if len(heap) < limit:
            heappush(heap, heap_entry)
        else:
            if priority > heap[0][0]:
                heappushpop(heap, heap_entry)
    if not heap:
        return []
    if prefers_lower:
        ordered = sorted(heap, key=lambda item: (item[2], item[1]))
    else:
        ordered = sorted(heap, key=lambda item: (-item[2], item[1]))
    return [item[3] for item in ordered]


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
    assert result.summary["objective"] == "sharpe"
    assert result.summary["combination_count"] == len(combos)
    assert "evaluations" not in result.summary
    assert "combinations" not in result.summary
    assert result.summary["success_count"] == len(combos)
    assert result.summary["failure_count"] == 0
    stats = result.summary["score_statistics"]
    assert pytest.approx(stats.get("count", 0.0)) == len(combos)
    combinations_uri = result.combinations_uri
    combinations = load_streamed_combinations(combinations_uri)
    assert len(combinations) == len(combos)
    assert combinations[0]["metrics"]["evaluation_mode"] == "vectorized"
    horizon_stats = result.horizons
    assert set(horizon_stats) == {"5m", "10m", "30m", "1h", "2h"}
    first_horizon = combinations[0]["metrics"]["horizon_statistics"]["5m"]
    assert "hit_rate" in first_horizon
    assert "sharpe_ratio" in first_horizon
    assert "max_drawdown" in first_horizon
    assert "return" in result.summary["rankings"]["horizon"]["5m"]
    aggregates = result.summary["horizon_aggregates"]
    assert "5m" in aggregates
    assert pytest.approx(aggregates["5m"]["samples"]) == len(combos)


@pytest.mark.anyio
async def test_engine_uses_executor(dataset: BacktestDataset) -> None:
    parameter_space = OptimizerParameterSpace(
        base={"window": [2, 3, 4, 5], "threshold": [0.01, 0.02]},
        features={},
    )

    engine = GridSearchBacktestEngine(
        {"mean-reversion": dataset},
        settings=OptimizerServiceSettings(vector_batch_max_combinations=3),
    )

    class _BackendFuture:
        __slots__ = ("_result",)

        def __init__(self, runs: Sequence[Any]) -> None:
            self._result = ExecutionResult(value=list(runs))

        def done(self) -> bool:
            return True

        def result(self) -> Sequence[Any]:
            return self._result.value or []

        def exception(self) -> BaseException | None:
            return self._result.error

        def execution_result(self) -> ExecutionResult[Sequence[Any]]:
            return self._result

    class _RecordingBackend:
        def __init__(self) -> None:
            self.submissions: list[tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], _BackendFuture]] = []
            self.completed_batches: list[tuple[_BackendFuture, ...]] = []

        def submit(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> _BackendFuture:
            runs = func(*args, **kwargs)
            future = _BackendFuture(runs)
            self.submissions.append((func, args, kwargs, future))
            return future

        def as_completed(self, futures: Iterable[_BackendFuture]) -> Iterator[_BackendFuture]:
            items = list(futures)
            self.completed_batches.append(tuple(items))
            for future in reversed(items):
                yield future

        def close(self) -> None:
            return None

    backend = _RecordingBackend()

    task = OptimizerTaskDefinition(
        id="executor-test",
        legacy_job_id="executor-test",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=parameter_space,
    )

    result = await engine.evaluate(task, backend=backend)

    combos = list(parameter_space.iter_combinations())
    batch_size = 3
    expected_batches = [
        [dict(combo.parameters) for combo in combos[index : index + batch_size]]
        for index in range(0, len(combos), batch_size)
    ]

    recorded_batches = [
        submission[1][2] for submission in backend.submissions
    ]

    assert recorded_batches == expected_batches

    expected_futures = tuple(submission[3] for submission in backend.submissions)
    assert backend.completed_batches == [expected_futures]
    assert result.samples == len(combos)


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

    combinations = load_streamed_combinations(result.combinations_uri)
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
    assert pytest.approx(result.summary["best_score"], rel=1e-6) == best_score
    assert result.summary["objective"] == "max_drawdown"
    combinations = load_streamed_combinations(result.combinations_uri)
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
    assert result.summary["objective"] == "sharpe"
    combinations = load_streamed_combinations(result.combinations_uri)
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
    assert result.summary["combination_count"] == len(combinations)
    assert len(result.summary["rankings"]["sharpe_ratio"]) == len(combinations)
    streamed = load_streamed_combinations(result.combinations_uri)
    features_in_results = {entry.get("feature") for entry in streamed}
    assert features_in_results == {"alpha", "beta"}
    horizon_rankings = result.summary["rankings"]["horizon"]
    assert set(horizon_rankings) == {"5m", "10m", "30m", "1h", "2h"}
    assert all("return" in stats and "hit_rate" in stats for stats in horizon_rankings.values())


@pytest.mark.anyio
async def test_engine_batches_large_combinations(
    engine_factory,
    large_parameter_space: OptimizerParameterSpace,
) -> None:
    task = OptimizerTaskDefinition(
        id="batched",
        legacy_job_id="job-batched",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=large_parameter_space,
    )

    baseline_engine = engine_factory(batch_max=None, topk_limit=10)
    batched_engine = engine_factory(batch_max=3, topk_limit=10)

    baseline_result = await baseline_engine.evaluate(task)
    batched_result = await batched_engine.evaluate(task)

    total_combos = large_parameter_space.combinations_count()
    assert baseline_result.samples == total_combos
    assert batched_result.samples == total_combos

    assert batched_result.best_parameters == baseline_result.best_parameters
    assert batched_result.summary["rankings"] == baseline_result.summary["rankings"]
    baseline_top = _strip_top_entries(baseline_result.summary["top_combinations"])
    batched_top = _strip_top_entries(batched_result.summary["top_combinations"])
    batched_settings = batched_engine._settings
    raw_batch_cap = batched_settings.vector_batch_max_combinations
    chunk_cap = max(1, int(batched_settings.chunk_max_combinations))
    batch_cap = 10 if raw_batch_cap is None else int(raw_batch_cap)
    expected_batched_size = min(10, batch_cap, chunk_cap)
    assert len(baseline_top) == 10
    assert len(batched_top) == expected_batched_size
    assert batched_top == baseline_top[:expected_batched_size]

    baseline_path = _uri_to_path(baseline_result.combinations_uri)
    batched_path = _uri_to_path(batched_result.combinations_uri)
    baseline_chunks = list(baseline_path.glob("*.parquet"))
    batched_chunks = list(batched_path.glob("*.parquet"))

    assert len(baseline_chunks) == 1
    expected_batches = math.ceil(total_combos / 3)
    assert len(batched_chunks) == expected_batches
    assert len(batched_chunks) > 1


@pytest.mark.anyio
async def test_engine_respects_topk_limit(
    engine_factory,
    large_parameter_space: OptimizerParameterSpace,
) -> None:
    topk_limit = 5
    task = OptimizerTaskDefinition(
        id="topk",
        legacy_job_id="job-topk",
        strategy_id="mean-reversion",
        objective="sharpe",
        metadata={},
        parameter_space=large_parameter_space,
    )

    engine = engine_factory(batch_max=3, topk_limit=topk_limit)
    result = await engine.evaluate(task)

    top_combos = result.summary["top_combinations"]
    settings = engine._settings
    raw_batch_cap = settings.vector_batch_max_combinations
    chunk_cap = max(1, int(settings.chunk_max_combinations))
    batch_cap = topk_limit if raw_batch_cap is None else int(raw_batch_cap)
    expected_limit = min(topk_limit, batch_cap, chunk_cap)
    assert len(top_combos) == expected_limit
    scores = [entry["score"] for entry in top_combos]
    assert scores == sorted(scores, reverse=True)
    assert pytest.approx(scores[0]) == result.summary["best_score"]

    streamed = load_streamed_combinations(result.combinations_uri)
    assert len(streamed) == large_parameter_space.combinations_count()

    prefers_lower = _objective_prefers_lower(result.summary["objective"])
    expected_top = _select_top_entries(
        streamed,
        limit=expected_limit,
        prefers_lower=prefers_lower,
    )
    expected_set = {
        tuple(sorted(entry["parameters"].items())) for entry in expected_top
    }
    top_set = {tuple(sorted(entry["parameters"].items())) for entry in top_combos}
    assert top_set == expected_set


@_REQUIRES_GPU
def test_gpu_flag_enables_gpu_backend(monkeypatch, dataset: BacktestDataset) -> None:
    controller = backtest_module._GPUAccelerationController()
    monkeypatch.setattr(backtest_module, "_GPU_ACCELERATION", controller)

    settings = OptimizerServiceSettings(enable_gpu=True)
    GridSearchBacktestEngine({"mean-reversion": dataset}, settings=settings)

    assert controller.is_active is True
    assert controller.backend in {"cupy"}

    controller.release()
    controller.disable()


def test_gpu_flag_fallback(monkeypatch, dataset: BacktestDataset, caplog) -> None:
    controller = backtest_module._GPUAccelerationController()
    monkeypatch.setattr(backtest_module, "_GPU_ACCELERATION", controller)

    original_import = builtins.__import__

    def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("cupy"):
            raise ImportError("cupy is not installed")
        if name.startswith("numba"):
            raise ImportError("numba is not installed")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    caplog.clear()

    with caplog.at_level(logging.WARNING):
        GridSearchBacktestEngine(
            {"mean-reversion": dataset},
            settings=OptimizerServiceSettings(enable_gpu=True),
        )

    assert controller.is_active is False
    assert controller.backend is None

    messages = [record.getMessage() for record in caplog.records]
    assert any("CuPy" in message for message in messages)
    assert any("Numba CUDA" in message for message in messages)

    controller.disable()


def test_backtest_dataset_granularity_falls_back_to_explicit_value() -> None:
    dataset = BacktestDataset(
        symbol="TEST-G",
        prices=[100.0, 101.0, 102.0],
        frequency="custom",
        granularity_minutes=2.5,
    )
    dataset.validate()
    assert _dataset_granularity_minutes(dataset) == pytest.approx(2.5)


def test_engine_translates_max_workers_for_local_dask_backend(
    monkeypatch: pytest.MonkeyPatch, dataset: BacktestDataset
) -> None:
    captured: dict[str, object] = {}

    class _FakeBackend:
        def __init__(
            self,
            *,
            settings: backtest_module.ExecutionBackendSettings,
            shared_data: object | None = None,
        ) -> None:
            captured["settings"] = settings
            captured["shared_data"] = shared_data

    monkeypatch.setattr(backtest_module, "DaskExecutionBackend", _FakeBackend)

    engine = GridSearchBacktestEngine(
        {"mean-reversion": dataset},
        settings=OptimizerServiceSettings(
            execution_backend="dask", execution_max_workers=6
        ),
    )

    backend = engine.create_execution_backend()
    assert isinstance(backend, _FakeBackend)

    settings = captured.get("settings")
    assert isinstance(settings, backtest_module.ExecutionBackendSettings)
    options = dict(settings.options or {})
    assert options.get("n_workers") == 6
    assert "execution_max_workers" not in options


def test_engine_omits_max_workers_for_remote_dask_backend(
    monkeypatch: pytest.MonkeyPatch, dataset: BacktestDataset
) -> None:
    captured: dict[str, object] = {}

    class _FakeBackend:
        def __init__(
            self,
            *,
            settings: backtest_module.ExecutionBackendSettings,
            shared_data: object | None = None,
        ) -> None:
            captured["settings"] = settings
            captured["shared_data"] = shared_data

    monkeypatch.setattr(backtest_module, "DaskExecutionBackend", _FakeBackend)

    engine = GridSearchBacktestEngine(
        {"mean-reversion": dataset},
        settings=OptimizerServiceSettings(
            execution_backend="dask",
            execution_max_workers=5,
            execution_options={"address": "tcp://cluster:8786"},
        ),
    )

    backend = engine.create_execution_backend()
    assert isinstance(backend, _FakeBackend)

    settings = captured.get("settings")
    assert isinstance(settings, backtest_module.ExecutionBackendSettings)
    options = dict(settings.options or {})
    assert "execution_max_workers" not in options
    assert "n_workers" not in options
    assert options.get("address") == "tcp://cluster:8786"
