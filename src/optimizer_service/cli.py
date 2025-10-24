"""Command line interface for the optimizer service."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Iterable, Sequence, TextIO, cast

from .application import create_app
from .config import OptimizerServiceSettings
from .metadata import describe_dom_storage, list_dom_symbols
from .schemas import PLAN_REPORT_COMPATIBILITY, PLAN_REPORT_SCHEMA_VERSION

__all__ = ["app", "parse_args", "collect_dom_coverage", "print_dom_coverage", "main"]

DEFAULT_HOST = os.getenv("OPTIMIZER_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.getenv("OPTIMIZER_PORT", "8001"))

app = create_app()


def _coverage_compatibility_payload() -> dict[str, object]:
    payload = dict(PLAN_REPORT_COMPATIBILITY)
    payload["schema"] = PLAN_REPORT_SCHEMA_VERSION
    return payload


def _resolve_service_settings() -> OptimizerServiceSettings | None:
    settings = getattr(app.state, "settings", None)
    if isinstance(settings, OptimizerServiceSettings):
        return settings
    if settings is not None and settings.__class__.__name__ == "OptimizerServiceSettings":
        required = (
            "execution_backend",
            "execution_max_workers",
            "enable_gpu",
            "vector_batch_target_memory_mb",
            "vector_batch_max_combinations",
            "topk_summary_limit",
        )
        if all(hasattr(settings, name) for name in required):
            return cast(OptimizerServiceSettings, settings)
    return None


def _compute_batch_estimate(settings: OptimizerServiceSettings) -> tuple[int, str]:
    chunk_cap = max(1, int(settings.chunk_max_combinations))
    estimate = chunk_cap
    parts = [f"chunk_max={chunk_cap}"]
    vector_cap = settings.vector_batch_max_combinations
    if vector_cap is None:
        parts.append("vector_max=unbounded")
    else:
        try:
            numeric_cap = max(1, int(vector_cap))
        except (TypeError, ValueError):
            numeric_cap = chunk_cap
        estimate = min(estimate, numeric_cap)
        parts.append(f"vector_max={numeric_cap}")
    return estimate, ", ".join(parts)


def _emit_runtime_banner(
    settings: OptimizerServiceSettings, *, stream: TextIO | None = None
) -> None:
    destination = stream or sys.stderr
    backend = (settings.execution_backend or "synchronous").strip() or "synchronous"
    scheduler = settings.execution_scheduler or "default"
    gpu_state = "enabled" if settings.enable_gpu else "disabled"
    batch_estimate, components = _compute_batch_estimate(settings)

    print(
        f"[optimizer] backend={backend} scheduler={scheduler} "
        f"workers={int(settings.execution_max_workers)} gpu={gpu_state}",
        file=destination,
    )
    print(
        f"[optimizer] batch<= {batch_estimate} (target_memory={float(settings.vector_batch_target_memory_mb):.1f} MiB; {components})",
        file=destination,
    )
    print(
        f"[optimizer] top_limit={int(settings.topk_summary_limit)} schema={PLAN_REPORT_SCHEMA_VERSION}",
        file=destination,
    )


def _normalise_symbols(symbols: Sequence[str] | None) -> list[str]:
    if not symbols:
        return []
    seen: set[str] = set()
    normalised: list[str] = []
    for entry in symbols:
        if not entry:
            continue
        token = entry.strip().upper()
        if not token or token in seen:
            continue
        seen.add(token)
        normalised.append(token)
    return normalised


def collect_dom_coverage(symbols: Sequence[str] | None = None, *, limit: int | None = None) -> list[dict[str, object]]:
    available = list_dom_symbols()
    targets = _normalise_symbols(symbols)
    if not targets:
        targets = available
    if limit is not None and limit <= 0:
        limit_value = None
    else:
        limit_value = limit
    settings = _resolve_service_settings()
    service_version = getattr(settings, "version", None) if settings else None
    top_limit = getattr(settings, "topk_summary_limit", None) if settings else None

    summaries: list[dict[str, object]] = []
    for symbol in targets:
        try:
            summary = describe_dom_storage(symbol, limit=limit_value)
        except RuntimeError as exc:
            summary = {"symbol": symbol, "error": str(exc)}
        else:
            summary = dict(summary)

        summary.setdefault("top_combinations", [])
        summary.setdefault("combinations_uri", None)
        if service_version is not None:
            summary.setdefault("service_version", service_version)
        if top_limit is not None:
            try:
                summary.setdefault("top_combination_limit", int(top_limit))
            except (TypeError, ValueError):
                pass
        summary.setdefault("schema_version", PLAN_REPORT_SCHEMA_VERSION)
        summary.setdefault("compatibility", _coverage_compatibility_payload())
        summaries.append(summary)
    return summaries


def print_dom_coverage(symbols: Sequence[str] | None, limit: int | None) -> int:
    try:
        coverage = collect_dom_coverage(symbols, limit=limit)
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(coverage, indent=2, ensure_ascii=False))
    return 0


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run optimizer FastAPI service")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Service host (default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Service port (default 8001)")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload for development")
    parser.add_argument(
        "--dom-coverage",
        nargs="*",
        metavar="SYMBOL",
        help="Display DOM storage coverage for the provided symbols (or all symbols if omitted) and exit",
    )
    parser.add_argument(
        "--dom-limit",
        type=int,
        default=5,
        help="Maximum number of DOM files to include per symbol when using --dom-coverage (0 = all)",
    )
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    settings = _resolve_service_settings()
    if settings is not None:
        _emit_runtime_banner(settings)
    if args.dom_coverage is not None:
        return print_dom_coverage(args.dom_coverage, args.dom_limit)
    from uvicorn import run

    run(app, host=args.host, port=args.port, reload=args.reload, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI passthrough
    raise SystemExit(main())
