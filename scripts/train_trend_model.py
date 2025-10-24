#!/usr/bin/env python3
"""Utility script for launching trend probability training runs."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4
from urllib import request as urllib_request
from urllib.error import URLError

from src.ai_model_ops import dependencies
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.runtime.training_runner import TrainingRunner, default_training_stages
from src.ai.trend_probability.registry import TrendModelRegistry


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Train the trend probability model")
    parser.add_argument("--symbol", default="BTC-USDT", help="Trading pair to model.")
    parser.add_argument("--timeframe", default="1h", help="Candle timeframe identifier.")
    parser.add_argument("--rows", type=int, default=256, help="Number of synthetic rows to generate when no dataset is provided.")
    parser.add_argument("--job-id", default=None, help="Optional job identifier to reuse.")
    parser.add_argument(
        "--use-ai-model-ops",
        action="store_true",
        help="Submit the job to the running AI Model Ops service instead of executing locally.",
    )
    parser.add_argument(
        "--api-url",
        default="http://localhost:8000/ai-model-ops/train_jobs",
        help="Endpoint used when --use-ai-model-ops is supplied.",
    )
    return parser


def _build_payload(args: argparse.Namespace) -> Mapping[str, Any]:
    now = datetime.now(UTC)
    request_payload = {
        "symbol": args.symbol,
        "timeframe": args.timeframe,
        "start_at": (now - timedelta(days=7)).isoformat(),
        "end_at": now.isoformat(),
        "features": ["price", "volume", "returns"],
        "synthetic_rows": args.rows,
    }
    return request_payload


def _submit_via_api(api_url: str, payload: Mapping[str, Any]) -> None:
    data = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(api_url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib_request.urlopen(req) as response:
            body = response.read().decode("utf-8")
    except URLError as exc:  # pragma: no cover - environment dependent
        raise SystemExit(f"Failed to submit job to AI Model Ops service: {exc}") from exc
    print(body)


def _run_locally(args: argparse.Namespace, payload: Mapping[str, Any]) -> None:
    settings = dependencies.get_settings()
    event_publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=dependencies.get_event_publisher().backend,
    )
    registry = TrendModelRegistry.from_settings(settings)
    stages = default_training_stages(settings=settings, event_publisher=event_publisher, registry=registry)
    checkpoint_manager = CheckpointManager(Path(settings.artifact_base_path))
    runner = TrainingRunner(
        stages=stages,
        checkpoint_manager=checkpoint_manager,
        event_publisher=event_publisher,
        job_type="training",
    )
    job_id = args.job_id or str(uuid4())
    result = runner.execute(job_id, payload)
    print(json.dumps({"job_id": result.job_id, "stages": result.stage_outputs}, indent=2))


def main() -> None:
    parser = _build_argument_parser()
    args = parser.parse_args()
    payload = _build_payload(args)

    if args.use_ai_model_ops:
        _submit_via_api(args.api_url, payload)
    else:
        _run_locally(args, payload)
if __name__ == "__main__":  # pragma: no cover - CLI entry point
    main()
