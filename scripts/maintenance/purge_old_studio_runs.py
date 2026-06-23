#!/usr/bin/env python3
"""Hard-delete old Strategy Studio backtest and simulation runs."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings


BACKTEST_RUNS = "studio_backtest_runs"
BACKTEST_CHILD_TABLES = (
    "studio_backtest_chart_chunks",
    "studio_backtest_curve_chunks",
    "studio_backtest_reports",
    "studio_backtest_trades",
    "studio_backtest_logs",
    "studio_backtest_ai_evaluations",
)
SIMULATION_RUNS = "studio_simulation_runs"
SIMULATION_CHILD_TABLES = (
    "studio_simulation_signal_events",
    "studio_simulation_risk_events",
    "studio_simulation_exit_events",
    "studio_simulation_order_events",
    "studio_simulation_logs",
    "studio_simulation_stages",
    "studio_simulation_reports",
    "studio_simulation_ai_evaluations",
)
DELETE_BATCH_SIZE = 500


def _load_root_env_if_needed() -> None:
    if os.getenv("MARIADB_URL"):
        return
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue
        if value.startswith(("'", '"')) and value.endswith(("'", '"')) and len(value) >= 2:
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        os.environ[key] = value


async def _fetch_run_ids(session, table: str, cutoff: datetime) -> list[str]:
    result = await session.execute(
        f"""
        SELECT run_id
        FROM {table}
        WHERE created_at < ?
        ORDER BY created_at ASC, id ASC
        """,
        (cutoff,),
    )
    return [str(row[0]) for row in result.fetchall() if row[0]]


async def _delete_runs(
    session,
    *,
    run_table: str,
    child_tables: tuple[str, ...],
    run_ids: list[str],
) -> dict[str, int]:
    if not run_ids:
        return {"runs": 0}
    deleted: dict[str, int] = {}
    for start in range(0, len(run_ids), DELETE_BATCH_SIZE):
        batch = run_ids[start : start + DELETE_BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        parameters = tuple(batch)
        for table in child_tables:
            result = await session.execute(
                f"DELETE FROM {table} WHERE run_id IN ({placeholders})",
                parameters,
            )
            deleted[table] = deleted.get(table, 0) + int(result.rowcount or 0)
        result = await session.execute(
            f"DELETE FROM {run_table} WHERE run_id IN ({placeholders})",
            parameters,
        )
        deleted["runs"] = deleted.get("runs", 0) + int(result.rowcount or 0)
    return deleted


def _print_counts(label: str, counts: dict[str, int]) -> None:
    details = ", ".join(f"{name}={count}" for name, count in counts.items())
    print(f"{label}: {details}")


async def _run(days: int, *, dry_run: bool) -> int:
    _load_root_env_if_needed()
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    engine = create_async_engine(DatabaseSettings.from_env())
    try:
        async with engine.session_factory()() as session:
            backtest_run_ids = await _fetch_run_ids(session, BACKTEST_RUNS, cutoff)
            simulation_run_ids = await _fetch_run_ids(session, SIMULATION_RUNS, cutoff)
            print(
                "studio run purge cutoff="
                f"{cutoff.isoformat()} backtest_runs={len(backtest_run_ids)} "
                f"simulation_runs={len(simulation_run_ids)} dry_run={dry_run}"
            )
            if dry_run:
                await session.rollback()
                return 0
            backtest_counts = await _delete_runs(
                session,
                run_table=BACKTEST_RUNS,
                child_tables=BACKTEST_CHILD_TABLES,
                run_ids=backtest_run_ids,
            )
            simulation_counts = await _delete_runs(
                session,
                run_table=SIMULATION_RUNS,
                child_tables=SIMULATION_CHILD_TABLES,
                run_ids=simulation_run_ids,
            )
            _print_counts("backtest_deleted", backtest_counts)
            _print_counts("simulation_deleted", simulation_counts)
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7, help="Delete runs created more than this many days ago.")
    parser.add_argument("--dry-run", action="store_true", help="Print matching run counts without deleting.")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be >= 1")
    return asyncio.run(_run(args.days, dry_run=args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
