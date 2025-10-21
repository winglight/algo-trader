#!/usr/bin/env python3
"""Optimizer Service demo entry point.

This demo now reuses the production `create_app` and packaged UI
templates/static assets. It configures an in-memory SQLite engine
and prepares optimizer tables so the service can run standalone.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from typing import Optional, List

from dotenv import load_dotenv
from loguru import logger

from src.optimizer_service.application import create_app
from src.optimizer_service.resources import OptimizerServiceResources
from src.optimizer_service.plan_repository import OPTIMIZER_PLANS_SCHEMA
from src.optimizer_service.repository import OPTIMIZER_JOBS_SCHEMA
from src.database.settings import DatabaseSettings
from src.database.engine import create_async_engine

DEFAULT_HOST = os.getenv("OPTIMIZER_HOST", "0.0.0.0")
DEFAULT_PORT = 8001


def _build_resources() -> tuple[OptimizerServiceResources, object]:
    """Create in-memory DB engine, ensure schema, and wrap as resources."""
    load_dotenv()

    db_settings = DatabaseSettings(dsn=os.getenv("OPTIMIZER_DB_DSN", "sqlite+memory://"))
    engine = create_async_engine(db_settings)

    async def setup_schema() -> None:
        async with engine.begin() as session:
            await session.execute(OPTIMIZER_JOBS_SCHEMA)
            await session.execute(OPTIMIZER_PLANS_SCHEMA)

    asyncio.run(setup_schema())

    resources = OptimizerServiceResources(
        database_factory=lambda: engine,
    )
    return resources, engine


def build_app():
    resources, _engine = _build_resources()
    app = create_app(resources=resources)
    return app


app = build_app()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run optimizer-only FastAPI service (demo)")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Service host (default from OPTIMIZER_HOST or 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Service port (default: 8001)")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload (development only)")
    return parser.parse_args(argv)


def configure_logging() -> None:
    try:
        logger.remove()
    except ValueError:
        pass
    logger.add(lambda msg: print(msg, end=""), level="INFO")


def main() -> None:
    args = parse_args()
    configure_logging()
    logger.info(
        f"Starting optimizer service on http://{args.host}:{args.port} "
        f"(reload={'on' if args.reload else 'off'})"
    )

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, reload=args.reload, log_level="info")


if __name__ == "__main__":
    main()
