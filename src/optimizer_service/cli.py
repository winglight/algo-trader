"""Command line interface for the optimizer service."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Iterable, Sequence

from .application import create_app
from .metadata import describe_dom_storage, list_dom_symbols

__all__ = ["app", "parse_args", "collect_dom_coverage", "print_dom_coverage", "main"]

DEFAULT_HOST = os.getenv("OPTIMIZER_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.getenv("OPTIMIZER_PORT", "8001"))

app = create_app()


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
    summaries: list[dict[str, object]] = []
    for symbol in targets:
        try:
            summary = describe_dom_storage(symbol, limit=limit_value)
        except RuntimeError as exc:
            summaries.append({"symbol": symbol, "error": str(exc)})
            continue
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
    if args.dom_coverage is not None:
        return print_dom_coverage(args.dom_coverage, args.dom_limit)
    from uvicorn import run

    run(app, host=args.host, port=args.port, reload=args.reload, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI passthrough
    raise SystemExit(main())
