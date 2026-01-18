#!/usr/bin/env python
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:  # pragma: no cover - CLI execution convenience
    sys.path.insert(0, str(PROJECT_ROOT))

from src.backtest_service.publisher import RedisRunStatePublisher
from src.backtest_service.repository import RunRepository
from src.backtest_service.settings import BacktestAppSettings
from src.backtest_service.state import RunStatus
from src.database.engine import create_async_engine
from src.database.engine import create_session_factory as build_session_factory
from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel


async def _recover_run(run_id: str, status: RunStatus, *, republish: bool) -> int:
    settings = BacktestAppSettings.from_env()
    engine = create_async_engine(settings.database)
    session_factory = build_session_factory(engine)
    repository = RunRepository(session_factory, retry_policy=settings.database.retry_policy)

    run = await repository.fetch(run_id)
    if run is None:
        print(f"Run {run_id!r} does not exist", file=sys.stderr)
        await engine.dispose()
        return 1

    if run.status == status:
        print(f"Run {run_id} already has status {status.value}")
        await engine.dispose()
        return 0

    updated = await repository.update_status(run_id, status)
    if updated is None:
        print(f"Failed to update run {run_id}", file=sys.stderr)
        await engine.dispose()
        return 1

    print(
        "Updated run",
        run_id,
        "from",
        run.status.value,
        "to",
        status.value,
    )

    if republish:
        redis_manager: Optional[RedisClientManager] = None
        publisher: Optional[RedisRunStatePublisher] = None
        try:
            redis_manager = RedisClientManager(settings.redis)
            channel = PubSubChannel(redis_manager)
            publisher = RedisRunStatePublisher(channel, prefix=settings.redis_channel_prefix)
            payload = updated.to_response().model_dump(mode="json")
            await publisher.publish(run_id, payload)
            print(f"Republished run state to Redis channel prefix {settings.redis_channel_prefix}")
        finally:
            if redis_manager is not None:
                await redis_manager.close()

    await engine.dispose()
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recover a failed backtest run by updating its status",
    )
    parser.add_argument("run_id", help="Identifier of the backtest run to recover")
    parser.add_argument(
        "--status",
        choices=[status.value for status in RunStatus],
        default=RunStatus.PENDING.value,
        help="Target status for the run (default: pending)",
    )
    parser.add_argument(
        "--republish",
        action="store_true",
        help="Republish the recovered state to Redis subscribers",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(list(argv or sys.argv[1:]))
    try:
        target_status = RunStatus(args.status)
    except ValueError:
        print(f"Invalid status: {args.status}", file=sys.stderr)
        return 1
    return asyncio.run(_recover_run(args.run_id, target_status, republish=args.republish))


if __name__ == "__main__":
    sys.exit(main())
