"""Lightweight Prometheus-style metrics helpers for AI Model Ops."""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from typing import Dict, Iterator, List, Mapping, Tuple

CONTENT_TYPE_LATEST = "text/plain; version=0.0.4"
_DURATION_BUCKETS = (30.0, 60.0, 120.0, 300.0, 900.0, float("inf"))
_INFERENCE_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, float("inf"))

_duration_buckets: Dict[str, List[int]] = {}
_duration_count: Dict[str, int] = {}
_duration_sum: Dict[str, float] = {}
_failure_count: Dict[str, int] = {}
_gpu_utilisation: Dict[str, float] = {}
_model_performance: Dict[tuple[str, str, str], float] = {}
_data_quality: Dict[tuple[str, str], float] = {}
_inference_latency_buckets: Dict[tuple[str, str], List[int]] = {}
_inference_latency_count: Dict[tuple[str, str], int] = {}
_inference_latency_sum: Dict[tuple[str, str], float] = {}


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


def record_model_performance(
    model_name: str,
    model_version: str,
    metrics: Mapping[str, float],
) -> None:
    """Record evaluation metrics for a model version."""

    for metric_name, value in metrics.items():
        try:
            metric_value = float(value)
        except (TypeError, ValueError):
            continue
        _model_performance[(model_name, model_version, metric_name)] = metric_value


def record_data_quality(dataset: str, metrics: Mapping[str, float]) -> None:
    """Record data quality metrics for a dataset or pipeline."""

    for metric_name, value in metrics.items():
        try:
            metric_value = float(value)
        except (TypeError, ValueError):
            continue
        _data_quality[(dataset, metric_name)] = metric_value


def record_inference_latency(
    model_name: str,
    model_version: str,
    latency_seconds: float,
) -> None:
    """Record inference latency observations for a model version."""

    try:
        elapsed = max(float(latency_seconds), 0.0)
    except (TypeError, ValueError):
        return
    key = (model_name, model_version)
    _inference_latency_sum[key] = _inference_latency_sum.get(key, 0.0) + elapsed
    _inference_latency_count[key] = _inference_latency_count.get(key, 0) + 1
    bucket_counts = _inference_latency_buckets.setdefault(key, [0] * len(_INFERENCE_LATENCY_BUCKETS))
    for index, boundary in enumerate(_INFERENCE_LATENCY_BUCKETS):
        if elapsed <= boundary:
            bucket_counts[index] += 1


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

    lines.append("# HELP ai_model_ops_model_performance Model evaluation metrics.")
    lines.append("# TYPE ai_model_ops_model_performance gauge")
    for (model_name, model_version, metric_name), value in sorted(_model_performance.items()):
        lines.append(
            "ai_model_ops_model_performance"
            f'{{model="{model_name}",version="{model_version}",metric="{metric_name}"}} {value}'
        )

    lines.append("# HELP ai_model_ops_data_quality Data quality metrics for training inputs.")
    lines.append("# TYPE ai_model_ops_data_quality gauge")
    for (dataset_name, metric_name), value in sorted(_data_quality.items()):
        lines.append(
            "ai_model_ops_data_quality"
            f'{{dataset="{dataset_name}",metric="{metric_name}"}} {value}'
        )

    lines.append("# HELP ai_model_ops_inference_latency_seconds Model inference latency.")
    lines.append("# TYPE ai_model_ops_inference_latency_seconds histogram")
    for (model_name, model_version), count in sorted(_inference_latency_count.items()):
        buckets = _inference_latency_buckets.get((model_name, model_version), [0] * len(_INFERENCE_LATENCY_BUCKETS))
        for index, boundary in enumerate(_INFERENCE_LATENCY_BUCKETS):
            le = _format_bucket(boundary)
            lines.append(
                "ai_model_ops_inference_latency_seconds_bucket"
                f'{{model="{model_name}",version="{model_version}",le="{le}"}} {buckets[index]}'
            )
        lines.append(
            "ai_model_ops_inference_latency_seconds_count"
            f'{{model="{model_name}",version="{model_version}"}} {count}'
        )
        lines.append(
            "ai_model_ops_inference_latency_seconds_sum"
            f'{{model="{model_name}",version="{model_version}"}} '
            f"{_inference_latency_sum.get((model_name, model_version), 0.0)}"
        )

    return "\n".join(lines).encode("utf-8")


def reset_metrics() -> None:
    """Reset all in-memory metric stores (used by tests)."""

    _duration_buckets.clear()
    _duration_count.clear()
    _duration_sum.clear()
    _failure_count.clear()
    _gpu_utilisation.clear()
    _model_performance.clear()
    _data_quality.clear()
    _inference_latency_buckets.clear()
    _inference_latency_count.clear()
    _inference_latency_sum.clear()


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
    "record_model_performance",
    "record_data_quality",
    "record_inference_latency",
    "reset_metrics",
    "snapshot_gpu_utilisation",
]
