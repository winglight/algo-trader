"""One-time helper to backfill missing strategy schedule timezones."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from typing import Sequence

from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory
from src.strategy.repository import StrategyRepository
from ati_shared_sdk.common.strategy_schedule import DEFAULT_TIMEZONE


async def _migrate(
    *,
    dsn: str,
    timezone: str,
    dry_run: bool,
) -> int:
    """Backfill schedule timezone values for strategies missing them."""

    settings = DatabaseSettings(dsn=dsn)
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)
    repository = StrategyRepository(session_factory, ensure_schema=True)

    updated = 0
    records = await repository.list()
    for record in records:
        schedule = record.schedule
        if schedule is None:
            continue
        timezone_raw = schedule.timezone
        if isinstance(timezone_raw, str) and timezone_raw.strip():
            continue

        windows: Sequence[str] = [
            f"{window.start} → {window.end}" for window in schedule.windows
        ]
        logging.warning(
            "Strategy '%s' has no stored timezone; defaulting to %s. windows=%s",
            record.title,
            timezone,
            ", ".join(windows) if windows else "(full day)",
        )
        schedule.timezone = timezone
        if dry_run:
            updated += 1
            continue

        config = record.to_config()
        config.schedule = schedule
        await repository.save(config)
        updated += 1

    await engine.dispose()
    return updated


def _resolve_dsn(candidate: str | None) -> str:
    """Resolve the database DSN from CLI arguments or environment variables."""

    if candidate and candidate.strip():
        return candidate.strip()

    env_keys = ("STRATEGY_DATABASE_URL", "MARIADB_URL", "DATABASE_URL")
    for key in env_keys:
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()

    raise SystemExit(
        "Database DSN is required. Provide --dsn or set STRATEGY_DATABASE_URL/MARIADB_URL."
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill missing timezone values for persisted strategy schedules.",
    )
    parser.add_argument(
        "--dsn",
        help="Database DSN (e.g. mariadb://user:pass@host:3306/db)",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help="Timezone to apply when a schedule record lacks one (default: %(default)s).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the affected strategies without writing updates.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging output.",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    dsn = _resolve_dsn(args.dsn)

    updated = asyncio.run(_migrate(dsn=dsn, timezone=args.timezone, dry_run=args.dry_run))

    if args.dry_run:
        logging.info("Dry run complete; %s schedules would be updated.", updated)
    else:
        logging.info("Migration complete; %s schedules updated.", updated)


if __name__ == "__main__":
    main()
