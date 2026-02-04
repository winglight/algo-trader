"""CLI entry point for starting the AI Model Ops Celery worker."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ai_model_ops.scheduler.celery_app import create_celery_app
from src.ai_model_ops.scheduler.config import SchedulerSettings


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start the AI Model Ops Celery worker")
    parser.add_argument("--loglevel", default="info", help="Logging level passed to Celery")
    parser.add_argument("--queues", nargs="*", help="Queues to consume; defaults to train/optimize")
    parser.add_argument(
        "--concurrency",
        type=int,
        help="Override worker concurrency for this process; defaults to the configured value",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = SchedulerSettings.from_config_file()

    try:
        app = create_celery_app(settings)
    except ModuleNotFoundError as exc:  # pragma: no cover - runtime safeguard
        raise SystemExit("Celery is not installed. Please install requirements before running the worker.") from exc

    queues = args.queues if args.queues else list(settings.queues)
    celery_args = ["worker", "--loglevel", args.loglevel, "-Q", ",".join(queues)]
    if args.concurrency is not None:
        celery_args.extend(["--concurrency", str(max(1, args.concurrency))])
    app.worker_main(celery_args)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI invocation
    sys.exit(main())
