"""Lightweight Prometheus-style metrics helpers for AI Model Ops."""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from typing import Dict, Iterator, List, Tuple

CONTENT_TYPE_LATEST = "text/plain; version=0.0.4"
_DURATION_BUCKETS = (30.0, 60.0, 120.0, 300.0, 900.0, float("inf"))

_duration_buckets: Dict[str, List[int]] = {}
_duration_count: Dict[str, int] = {}
_duration_sum: Dict[str, float] = {}
_failure_count: Dict[str, int] = {}
_gpu_utilisation: Dict[str, float] = {}


@contextmanager
def record_job_run(job_type: str) -> Iterator[None]:
    """Context manager recording timing, failure and GPU utilisation data."""

    start_time = time.perf_counter()
    try:
        yield
    except Exception:
        _failure_count[job_type] = _failure_count.get(job_type, 0) + 1
        raise
    finally:
        elapsed = max(time.perf_counter() - start_time, 0.0)
        _duration_sum[job_type] = _duration_sum.get(job_type, 0.0) + elapsed
        _duration_count[job_type] = _duration_count.get(job_type, 0) + 1
        bucket_counts = _duration_buckets.setdefault(job_type, [0] * len(_DURATION_BUCKETS))
        for index, boundary in enumerate(_DURATION_BUCKETS):
            if elapsed <= boundary:
                bucket_counts[index] += 1
        for device, ratio in _collect_gpu_utilisation():
            _gpu_utilisation[device] = ratio


def collect_metrics() -> bytes:
    """Serialize metrics to the Prometheus text exposition format."""

    lines = []
    lines.append("# HELP ai_model_ops_job_duration_seconds Execution time of AI Model Ops jobs.")
    lines.append("# TYPE ai_model_ops_job_duration_seconds histogram")
    for job_type in sorted(_duration_count.keys()):
        buckets = _duration_buckets.get(job_type, [0] * len(_DURATION_BUCKETS))
        for index, boundary in enumerate(_DURATION_BUCKETS):
            le = _format_bucket(boundary)
            lines.append(
                f'ai_model_ops_job_duration_seconds_bucket{{job_type="{job_type}",le="{le}"}} '
                f"{buckets[index]}"
            )
        lines.append(
            f'ai_model_ops_job_duration_seconds_count{{job_type="{job_type}"}} '
            f"{_duration_count.get(job_type, 0)}"
        )
        lines.append(
            f'ai_model_ops_job_duration_seconds_sum{{job_type="{job_type}"}} '
            f"{_duration_sum.get(job_type, 0.0)}"
        )

    lines.append("# HELP ai_model_ops_job_failures_total Count of AI Model Ops jobs that failed.")
    lines.append("# TYPE ai_model_ops_job_failures_total counter")
    for job_type in sorted(set(_duration_count.keys()) | set(_failure_count.keys())):
        lines.append(
            f'ai_model_ops_job_failures_total{{job_type="{job_type}"}} '
            f"{_failure_count.get(job_type, 0)}"
        )

    lines.append("# HELP ai_model_ops_gpu_utilisation_ratio GPU memory utilisation ratio.")
    lines.append("# TYPE ai_model_ops_gpu_utilisation_ratio gauge")
    if not _gpu_utilisation:
        lines.append('ai_model_ops_gpu_utilisation_ratio{device="cuda:0"} 0.0')
    else:
        for device in sorted(_gpu_utilisation.keys()):
            ratio = _gpu_utilisation[device]
            lines.append(f'ai_model_ops_gpu_utilisation_ratio{{device="{device}"}} {ratio}')

    return "\n".join(lines).encode("utf-8")


def reset_metrics() -> None:
    """Reset all in-memory metric stores (used by tests)."""

    _duration_buckets.clear()
    _duration_count.clear()
    _duration_sum.clear()
    _failure_count.clear()
    _gpu_utilisation.clear()


def snapshot_gpu_utilisation() -> Dict[str, float]:
    """Return a shallow copy of the latest recorded GPU utilisation ratios."""

    return dict(_gpu_utilisation)


def _collect_gpu_utilisation() -> Tuple[Tuple[str, float], ...]:
    try:
        import torch

        if torch.cuda.is_available():
            utilisation = []
            for index in range(torch.cuda.device_count()):
                total = float(torch.cuda.get_device_properties(index).total_memory)
                reserved = float(torch.cuda.memory_reserved(index))
                ratio = reserved / total if total else 0.0
                utilisation.append((f"cuda:{index}", _clamp_ratio(ratio)))
            if utilisation:
                return tuple(utilisation)
    except Exception:
        pass

    return (("cuda:0", 0.0),)


def _clamp_ratio(value: float) -> float:
    if math.isnan(value) or math.isinf(value):
        return 0.0
    return max(0.0, min(value, 1.0))


def _format_bucket(value: float) -> str:
    return "+Inf" if math.isinf(value) else f"{value}"


__all__ = [
    "CONTENT_TYPE_LATEST",
    "collect_metrics",
    "record_job_run",
    "reset_metrics",
    "snapshot_gpu_utilisation",
]

