#!/usr/bin/env python3
"""Compare backtest artefacts with database records."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.backtest_service.validation import compare_orders_csv_to_db
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="Backtest run identifier to validate.")
    parser.add_argument(
        "--orders-csv",
        required=True,
        help="Path to the exported orders CSV file produced by PersistenceManager.",
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="MariaDB/MySQL DSN containing the backtest fills table.",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=1e-9,
        help="Absolute tolerance for floating point comparisons.",
    )
    return parser


async def main_async(args: argparse.Namespace) -> int:
    import os
    dsn = args.dsn or os.environ.get("MARIADB_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("Database DSN is required and must be MariaDB/MySQL.")
    settings = DatabaseSettings(dsn=dsn)
    engine = create_async_engine(settings)
    session_factory = engine.session_factory()

    orders_path = Path(args.orders_csv)
    mismatches = await compare_orders_csv_to_db(
        session_factory, args.run_id, orders_path, float_tolerance=args.tolerance
    )
    await engine.dispose()

    if mismatches:
        for mismatch in mismatches:
            print(f"[{mismatch.kind}] {mismatch.message}", file=sys.stderr)
        return 1

    print("Orders CSV matches database fills.")
    return 0


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    exit_code = asyncio.run(main_async(args))
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
