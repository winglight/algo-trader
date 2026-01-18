#!/usr/bin/env python3
"""Run representative optimizer tasks and record performance metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import platform
import sys
import tracemalloc
from typing import Any, Iterable, Mapping, Sequence


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.optimizer_service import OptimizerService, OptimizerServiceSettings
from src.optimizer_service.models import (
    OptimizerJobRequest,
    OptimizerJobStatus,
    OptimizerParameterSpace,
)
from src.optimizer_service.worker import OptimizerWorker


@dataclass(slots=True)
class ScenarioConfig:
    """Definition of an optimizer benchmark scenario."""

    name: str
    strategy_id: str
    plan_id: str
    parameter_space: OptimizerParameterSpace
    objective: str = "sharpe"

    @property
    def combination_count(self) -> int:
        return self.parameter_space.combinations_count()


@dataclass(slots=True)
class ScenarioResult:
    """Captured metrics for a completed benchmark scenario."""

    name: str
    status: str
    runtime_seconds: float
    peak_memory_bytes: int
    combination_count: int
    chunk_mode: bool
    started_at: str
    completed_at: str
    samples: int
    combinations_uri: str | None = None
    top_combinations: list[dict[str, Any]] = field(default_factory=list)
    best_combination: dict[str, Any] | None = None
    statistics: dict[str, Any] = field(default_factory=dict)
    chunk_statistics: dict[str, Any] | None = None
    comparison: dict[str, Any] | None = None


def _build_default_scenarios(prefix: str) -> list[ScenarioConfig]:
    """Return representative optimizer scenarios for benchmarking."""

    common_strategy = "benchmark-strategy"
    base_parameters = OptimizerParameterSpace(
        base={
            "alpha": tuple(round(0.1 + i * 0.05, 2) for i in range(4)),
            "beta": (1, 2, 3, 4, 5),
        },
    )
    extensive_parameters = OptimizerParameterSpace(
        base={
            "alpha": tuple(round(0.05 + i * 0.05, 2) for i in range(10)),
            "beta": tuple(range(1, 11)),
            "gamma": tuple(round(0.1 * i, 2) for i in range(5)),
        },
    )

    return [
        ScenarioConfig(
            name="small-grid",
            strategy_id=common_strategy,
            plan_id=f"{prefix}-small",
            parameter_space=base_parameters,
        ),
        ScenarioConfig(
            name="chunked-grid",
            strategy_id=common_strategy,
            plan_id=f"{prefix}-chunked",
            parameter_space=extensive_parameters,
        ),
    ]


def _collect_hardware_profile() -> dict[str, Any]:
    """Gather a lightweight description of the runtime environment."""

    info: dict[str, Any] = {
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "processor": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(),
    }
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        info["memory_total_bytes"] = vm.total
        info["memory_available_bytes"] = vm.available
    except Exception:
        info["memory_total_bytes"] = None
        info["memory_available_bytes"] = None
    return info


async def _wait_for_completion(
    service: OptimizerService, job_id: str, *, poll_interval: float = 0.05
) -> OptimizerJobStatus:
    """Poll job status until completion or failure."""

    while True:
        snapshot = await service.get_job(job_id)
        if snapshot is not None and snapshot.status in {
            OptimizerJobStatus.COMPLETED,
            OptimizerJobStatus.FAILED,
        }:
            return snapshot.status
        await asyncio.sleep(poll_interval)


def _normalise_value(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _normalise_value(val) for key, val in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_normalise_value(val) for val in value]
    return str(value)


def _normalise_top_entries(value: Any) -> list[dict[str, Any]]:
    if not value:
        return []
    entries: list[dict[str, Any]] = []
    if isinstance(value, Mapping):
        value = value.get("top_combinations")
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return entries
    for entry in value:
        if isinstance(entry, Mapping):
            entries.append({str(key): _normalise_value(val) for key, val in entry.items()})
        else:
            entries.append({"value": _normalise_value(entry)})
    return entries


def _extract_best_combination(summary: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(summary, Mapping):
        return None
    candidate = summary.get("best_combination")
    if isinstance(candidate, Mapping):
        return {str(key): _normalise_value(val) for key, val in candidate.items()}
    return None


def _extract_statistics(summary: Mapping[str, Any], samples: int) -> dict[str, Any]:
    stats: dict[str, Any] = {"samples": int(samples)}
    keys = (
        "combination_count",
        "evaluations",
        "success_count",
        "failure_count",
        "tested",
        "tested_combinations",
        "successful_combinations",
    )
    for key in keys:
        value = summary.get(key)
        if isinstance(value, (int, float)):
            stats[key] = int(value) if float(value).is_integer() else float(value)
    best_score = summary.get("best_score")
    if isinstance(best_score, (int, float)):
        stats["best_score"] = float(best_score)
    objective = summary.get("objective")
    if isinstance(objective, str):
        stats["objective"] = objective
    score_stats = summary.get("score_statistics")
    if isinstance(score_stats, Mapping):
        stats["score_statistics"] = {
            str(key): _normalise_value(value) for key, value in score_stats.items()
        }
    return stats


def _extract_chunk_statistics(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(metadata, Mapping):
        return None
    chunk_state = metadata.get("_chunks")
    if not isinstance(chunk_state, Mapping):
        return None
    total = chunk_state.get("count")
    total_chunks = int(total) if isinstance(total, (int, float)) else None
    completed_raw = chunk_state.get("completed_chunks")
    completed_chunks = 0
    if isinstance(completed_raw, Sequence) and not isinstance(completed_raw, (str, bytes)):
        completed_chunks = len(completed_raw)
    progress = chunk_state.get("progress")
    success = 0
    failed = 0
    if isinstance(progress, Mapping):
        for detail in progress.values():
            if not isinstance(detail, Mapping):
                continue
            status = detail.get("status")
            if status == "completed":
                success += 1
            elif status == "failed":
                failed += 1
    if success == 0 and completed_chunks:
        success = completed_chunks
    chunk_stats: dict[str, Any] = {
        "total": total_chunks,
        "completed": completed_chunks,
        "success": success,
        "failed": failed,
    }
    return chunk_stats


async def _execute_scenario(
    scenario: ScenarioConfig,
    *,
    settings: OptimizerServiceSettings,
    poll_interval: float,
) -> ScenarioResult:
    """Run an optimizer scenario and measure runtime + peak memory usage."""

    service = OptimizerService(settings=settings)
    worker = OptimizerWorker(
        service,
        concurrency=settings.worker_concurrency,
        poll_interval=settings.worker_poll_interval,
    )
    await worker.start()
    try:
        start_time = datetime.now(timezone.utc)
        tracemalloc.start()
        timer_start = asyncio.get_running_loop().time()

        request = OptimizerJobRequest(
            strategy_id=scenario.strategy_id,
            parameter_space=scenario.parameter_space.copy(),
            objective=scenario.objective,
            metadata={
                "plan_id": scenario.plan_id,
                "scenario": scenario.name,
            },
            plan_id=scenario.plan_id,
        )

        snapshot = await service.submit_job(request)
        job_id = snapshot.id or snapshot.legacy_job_id
        if not job_id:
            raise RuntimeError("Optimizer job did not return an identifier")

        status = await _wait_for_completion(service, job_id, poll_interval=poll_interval)
        timer_stop = asyncio.get_running_loop().time()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        completed_time = datetime.now(timezone.utc)

        final_snapshot = await service.get_job(job_id)
        if final_snapshot is None or final_snapshot.result is None:
            raise RuntimeError("Optimizer job completed without a result snapshot")

        result_summary = (
            final_snapshot.result.summary
            if isinstance(final_snapshot.result.summary, Mapping)
            else {}
        )
        top_entries = _normalise_top_entries(result_summary.get("top_combinations"))
        best_entry = _extract_best_combination(result_summary)
        statistics = _extract_statistics(result_summary, final_snapshot.result.samples)
        chunk_stats = _extract_chunk_statistics(final_snapshot.metadata)

        return ScenarioResult(
            name=scenario.name,
            status=status.value,
            runtime_seconds=timer_stop - timer_start,
            peak_memory_bytes=int(peak),
            combination_count=scenario.combination_count,
            chunk_mode=scenario.combination_count
            > settings.chunk_combination_threshold,
            started_at=start_time.isoformat(),
            completed_at=completed_time.isoformat(),
            samples=final_snapshot.result.samples,
            combinations_uri=final_snapshot.result.combinations_uri,
            top_combinations=top_entries,
            best_combination=best_entry,
            statistics=statistics,
            chunk_statistics=chunk_stats,
        )
    finally:
        await worker.stop()
        await service.shutdown()


async def _run_benchmarks(
    scenarios: Iterable[ScenarioConfig],
    *,
    settings: OptimizerServiceSettings,
    poll_interval: float,
) -> list[ScenarioResult]:
    results: list[ScenarioResult] = []
    for scenario in scenarios:
        result = await _execute_scenario(
            scenario, settings=settings, poll_interval=poll_interval
        )
        results.append(result)
    return results


def _default_output_path(root: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return root / f"optimizer_benchmark_{timestamp}.json"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run optimizer benchmark scenarios and collect metrics."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=(
            "Path to store raw benchmark JSON data. "
            "Defaults to data/benchmarks/optimizer_benchmark_<timestamp>.json."
        ),
    )
    parser.add_argument(
        "--plan-prefix",
        default="benchmark-plan",
        help="Prefix applied to generated plan identifiers.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.05,
        help="Seconds between job status polls.",
    )
    parser.add_argument(
        "--execution-backend",
        default=None,
        help="Execution backend override (e.g. synchronous, thread, process, dask)",
    )
    parser.add_argument(
        "--execution-max-workers",
        type=int,
        default=None,
        help="Maximum workers for the execution backend.",
    )
    parser.add_argument(
        "--worker-concurrency",
        type=int,
        default=1,
        help="Optimizer worker concurrency (default: 1).",
    )
    parser.add_argument(
        "--vector-batch-target-memory-mb",
        type=float,
        default=None,
        help="Target memory budget (MiB) for vector batches.",
    )
    parser.add_argument(
        "--vector-batch-max-combinations",
        default="__default__",
        help="Maximum combinations per vector batch (use 'none' to disable cap).",
    )
    parser.add_argument(
        "--topk-summary-limit",
        type=int,
        default=None,
        help="Top-N summary limit for optimizer results.",
    )
    parser.add_argument(
        "--chunk-combination-threshold",
        type=int,
        default=None,
        help="Combination threshold that triggers chunked execution.",
    )
    parser.add_argument(
        "--chunk-max-combinations",
        type=int,
        default=None,
        help="Maximum combinations per chunk when chunking is active.",
    )
    parser.add_argument(
        "--compare-baseline",
        action="store_true",
        help="Run a single-batch baseline for Top-N/best combination comparison.",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()

    benchmark_root = Path("data/benchmarks")
    benchmark_root.mkdir(parents=True, exist_ok=True)
    output_path = args.output or _default_output_path(benchmark_root)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    scenarios = _build_default_scenarios(args.plan_prefix)
    settings_kwargs: dict[str, Any] = {
        "publish_progress": False,
        "publish_results": False,
        "worker_concurrency": max(1, int(args.worker_concurrency)),
        "worker_poll_interval": args.poll_interval,
    }
    if args.execution_backend:
        settings_kwargs["execution_backend"] = args.execution_backend
    if args.execution_max_workers is not None:
        settings_kwargs["execution_max_workers"] = max(1, args.execution_max_workers)
    if args.vector_batch_target_memory_mb is not None:
        settings_kwargs["vector_batch_target_memory_mb"] = max(
            1.0, args.vector_batch_target_memory_mb
        )
    vector_max_arg = args.vector_batch_max_combinations
    if vector_max_arg != "__default__":
        token = str(vector_max_arg).strip().lower()
        if token in {"", "none"}:
            settings_kwargs["vector_batch_max_combinations"] = None
        else:
            try:
                numeric = int(token)
            except ValueError as exc:  # pragma: no cover - CLI validation
                raise ValueError(
                    "--vector-batch-max-combinations must be an integer or 'none'"
                ) from exc
            settings_kwargs["vector_batch_max_combinations"] = max(1, numeric)
    if args.topk_summary_limit is not None:
        settings_kwargs["topk_summary_limit"] = max(1, args.topk_summary_limit)
    if args.chunk_combination_threshold is not None:
        settings_kwargs["chunk_combination_threshold"] = max(
            0, args.chunk_combination_threshold
        )
    if args.chunk_max_combinations is not None:
        settings_kwargs["chunk_max_combinations"] = max(1, args.chunk_max_combinations)

    settings = OptimizerServiceSettings(**settings_kwargs)

    baseline_settings: OptimizerServiceSettings | None = None
    if args.compare_baseline:
        baseline_kwargs = dict(settings_kwargs)
        baseline_kwargs.update(
            {
                "execution_backend": "synchronous",
                "execution_max_workers": 1,
                "vector_batch_max_combinations": None,
                "chunk_combination_threshold": 10**9,
            }
        )
        baseline_kwargs.setdefault(
            "chunk_max_combinations", settings.chunk_max_combinations
        )
        baseline_settings = OptimizerServiceSettings(**baseline_kwargs)

    results = asyncio.run(
        _run_benchmarks(
            scenarios,
            settings=settings,
            poll_interval=args.poll_interval,
        )
    )

    baseline_results: dict[str, ScenarioResult] = {}
    if baseline_settings is not None:
        baseline_run = asyncio.run(
            _run_benchmarks(
                scenarios,
                settings=baseline_settings,
                poll_interval=args.poll_interval,
            )
        )
        baseline_results = {result.name: result for result in baseline_run}
        for result in results:
            reference = baseline_results.get(result.name)
            if reference is None:
                continue
            limit = min(len(result.top_combinations), len(reference.top_combinations))
            top_match = (
                result.top_combinations[:limit] == reference.top_combinations[:limit]
            )
            best_match = result.best_combination == reference.best_combination
            result.comparison = {
                "baseline_status": reference.status,
                "top_match": top_match,
                "best_match": best_match,
                "baseline_top": reference.top_combinations[:limit],
                "baseline_best_combination": reference.best_combination,
                "baseline_samples": reference.samples,
            }

    hardware = _collect_hardware_profile()
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "hardware": hardware,
        "settings": {
            "chunk_combination_threshold": settings.chunk_combination_threshold,
            "chunk_max_combinations": settings.chunk_max_combinations,
            "execution_backend": settings.execution_backend,
            "execution_max_workers": settings.execution_max_workers,
            "worker_concurrency": settings.worker_concurrency,
            "vector_batch_target_memory_mb": settings.vector_batch_target_memory_mb,
            "vector_batch_max_combinations": settings.vector_batch_max_combinations,
            "topk_summary_limit": settings.topk_summary_limit,
        },
        "scenarios": [asdict(result) for result in results],
    }

    with output_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)

    print(f"Benchmark results saved to {output_path}")
    for result in results:
        runtime = f"{result.runtime_seconds:.4f} s"
        peak_mb = result.peak_memory_bytes / (1024 ** 2)
        chunk_summary = ""
        if result.chunk_statistics:
            total = result.chunk_statistics.get("total")
            completed = result.chunk_statistics.get("completed")
            failed = result.chunk_statistics.get("failed")
            chunk_summary = (
                f", chunks={completed}/{total if total is not None else '?'}"
                f" (failures={failed})"
            )
        print(
            f" - {result.name}: status={result.status}, runtime={runtime}, "
            f"peak_memory={peak_mb:.3f} MiB, combinations={result.combination_count}, "
            f"top={len(result.top_combinations)}{chunk_summary}"
        )
        if result.comparison:
            status = "match" if result.comparison.get("top_match") else "mismatch"
            best_status = (
                "match" if result.comparison.get("best_match") else "mismatch"
            )
            print(
                f"   · comparison: top={status}, best={best_status}, "
                f"baseline_samples={result.comparison.get('baseline_samples')}"
            )


if __name__ == "__main__":
    main()
