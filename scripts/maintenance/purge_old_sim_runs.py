#!/usr/bin/env python3
"""Delete Simulation Service runs older than the current UTC day."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings


DELETE_BATCH_SIZE = 1000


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


def _utc_day_start() -> datetime:
    now = datetime.now(timezone.utc)
    return datetime(now.year, now.month, now.day, tzinfo=timezone.utc)


async def _fetch_old_run_ids(session, cutoff: datetime) -> list[str]:
    result = await session.execute(
        """
        SELECT sim_run_id
        FROM sim_runs
        WHERE created_at < ?
        ORDER BY created_at ASC, sim_run_id ASC
        """,
        (cutoff,),
    )
    return [str(row[0]) for row in result.fetchall() if row[0]]


async def _delete_batch(session, run_ids: list[str]) -> dict[str, int]:
    if not run_ids:
        return {"sim_runs": 0, "sim_results": 0, "exec_plans": 0}
    placeholders = ", ".join("?" for _ in run_ids)
    parameters = tuple(run_ids)
    counts: dict[str, int] = {}
    for table in ("sim_results", "exec_plans"):
        result = await session.execute(
            f"DELETE FROM {table} WHERE sim_run_id IN ({placeholders})",
            parameters,
        )
        counts[table] = int(result.rowcount or 0)
    result = await session.execute(
        f"DELETE FROM sim_runs WHERE sim_run_id IN ({placeholders})",
        parameters,
    )
    counts["sim_runs"] = int(result.rowcount or 0)
    return counts


async def _run(*, dry_run: bool) -> int:
    _load_root_env_if_needed()
    cutoff = _utc_day_start()
    engine = create_async_engine(DatabaseSettings.from_env())
    totals = {"sim_runs": 0, "sim_results": 0, "exec_plans": 0}
    try:
        async with engine.session_factory()() as session:
            run_ids = await _fetch_old_run_ids(session, cutoff)
            print(
                "sim run purge cutoff="
                f"{cutoff.isoformat()} matching_runs={len(run_ids)} dry_run={dry_run}"
            )
            if dry_run:
                await session.rollback()
                return 0
            for start in range(0, len(run_ids), DELETE_BATCH_SIZE):
                counts = await _delete_batch(session, run_ids[start : start + DELETE_BATCH_SIZE])
                for key, value in counts.items():
                    totals[key] = totals.get(key, 0) + value
            print(
                "sim run purge deleted "
                + ", ".join(f"{name}={count}" for name, count in totals.items())
            )
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print matching run counts without deleting.")
    args = parser.parse_args()
    return asyncio.run(_run(dry_run=args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
