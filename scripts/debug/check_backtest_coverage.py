#!/usr/bin/env python3
"""Run backtest tests under tracing and enforce minimum coverage."""

from __future__ import annotations

import argparse
import sys
import trace
from pathlib import Path
import ast
from typing import Iterable

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _gather_coverage(
    results: trace.CoverageResults, targets: Iterable[Path]
) -> tuple[int, int, list[tuple[Path, int, int]]]:
    executed_total = 0
    statements_total = 0
    per_file: list[tuple[Path, int, int]] = []
    target_roots = [target.resolve() for target in targets]

    target_files: dict[Path, set[int]] = {}
    for root in target_roots:
        if root.is_file():
            files = [root]
        else:
            files = [path for path in root.rglob("*.py") if path.is_file()]
        for file_path in files:
            try:
                tree = ast.parse(file_path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            statement_lines = {
                node.lineno for node in ast.walk(tree) if isinstance(node, ast.stmt)
            }
            if statement_lines:
                target_files[file_path.resolve()] = statement_lines

    executed_map: dict[Path, set[int]] = {}
    for (filename, lineno), count in results.counts.items():
        if count <= 0:
            continue
        path = Path(filename).resolve()
        if path in target_files:
            executed_map.setdefault(path, set()).add(int(lineno))

    for path, statements in sorted(target_files.items(), key=lambda item: item[0].as_posix()):
        total = len(statements)
        executed = len(statements & executed_map.get(path, set()))
        statements_total += total
        executed_total += executed
        per_file.append((path, executed, total))

    per_file.sort(key=lambda item: item[0].as_posix())
    return executed_total, statements_total, per_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--threshold",
        type=float,
        default=80.0,
        help="Minimum required coverage percentage across target modules.",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=[
            "src/backtest_service/accounts",
            "src/backtest_service/matching",
            "src/backtest_service/validation",
        ],
        help="Target package or directory to include in coverage calculations.",
    )
    parser.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        default=["tests/backtest"],
        help="Arguments forwarded directly to pytest.",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    pytest_args = [arg for arg in args.pytest_args if arg != "--"]
    if not pytest_args:
        pytest_args = ["tests/backtest"]

    tracer = trace.Trace(count=True, trace=False, ignoredirs=[])
    exit_code = tracer.runfunc(pytest.main, pytest_args)
    if exit_code != 0:
        raise SystemExit(exit_code)

    results = tracer.results()
    targets = [(ROOT / target) for target in args.target]
    executed, statements, per_file = _gather_coverage(results, targets)

    if statements == 0:
        print("No statements recorded for the requested targets.", file=sys.stderr)
        raise SystemExit(1)

    coverage = (executed / statements) * 100.0
    print(f"Backtest coverage: {coverage:.2f}% ({executed}/{statements} lines)")
    for path, executed_lines, total_lines in per_file:
        percent = (executed_lines / total_lines) * 100.0 if total_lines else 100.0
        relative = path.relative_to(ROOT)
        print(f"  {relative}: {percent:.2f}% ({executed_lines}/{total_lines})")

    if coverage < args.threshold:
        print(
            f"Coverage {coverage:.2f}% is below the required {args.threshold:.2f}% threshold.",
            file=sys.stderr,
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
