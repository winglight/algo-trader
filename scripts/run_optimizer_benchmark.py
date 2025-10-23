#!/usr/bin/env python3
"""Run representative optimizer tasks and record performance metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
import platform
import sys
import tracemalloc
from typing import Any, Iterable


ROOT_DIR = Path(__file__).resolve().parents[1]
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

    await worker.stop()
    await service.shutdown()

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
    )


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
    return parser.parse_args()


def main() -> None:
    args = _parse_args()

    benchmark_root = Path("data/benchmarks")
    benchmark_root.mkdir(parents=True, exist_ok=True)
    output_path = args.output or _default_output_path(benchmark_root)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    scenarios = _build_default_scenarios(args.plan_prefix)
    settings = OptimizerServiceSettings(
        publish_progress=False,
        publish_results=False,
        worker_concurrency=1,
        worker_poll_interval=args.poll_interval,
    )

    results = asyncio.run(
        _run_benchmarks(
            scenarios,
            settings=settings,
            poll_interval=args.poll_interval,
        )
    )

    hardware = _collect_hardware_profile()
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "hardware": hardware,
        "settings": {
            "chunk_combination_threshold": settings.chunk_combination_threshold,
            "chunk_max_combinations": settings.chunk_max_combinations,
        },
        "scenarios": [asdict(result) for result in results],
    }

    with output_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)

    print(f"Benchmark results saved to {output_path}")
    for result in results:
        runtime = f"{result.runtime_seconds:.4f} s"
        peak_mb = result.peak_memory_bytes / (1024 ** 2)
        print(
            f" - {result.name}: status={result.status}, runtime={runtime}, "
            f"peak_memory={peak_mb:.3f} MiB, combinations={result.combination_count}"
        )


if __name__ == "__main__":
    main()
