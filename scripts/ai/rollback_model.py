#!/usr/bin/env python3
"""Rollback a previously deployed trend probability model version."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Mapping

from src.ai_model_ops import dependencies
from src.ai.trend_probability.registry import TrendModelRegistry


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rollback a deployed model to a prior registry version")
    parser.add_argument("--version", required=True, help="Registry version identifier to roll back to")
    parser.add_argument("--target-env", default="staging", help="Deployment environment label")
    parser.add_argument("--reason", help="Optional description for the rollback entry")
    parser.add_argument("--dry-run", action="store_true", help="Preview the rollback without updating logs")
    return parser


def _load_version_metadata(registry: TrendModelRegistry, version: str) -> Mapping[str, object]:
    artifact_path = registry.storage_path / f"{version}.json"
    if not artifact_path.exists():
        raise FileNotFoundError(f"Version '{version}' not found under {registry.storage_path}")
    with artifact_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _append_deployment_log(entry: Mapping[str, object]) -> Path:
    log_dir = Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "deployments.log"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return log_path


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    settings = dependencies.get_settings()
    registry = TrendModelRegistry.from_settings(settings)
    metadata = _load_version_metadata(registry, args.version)

    entry = {
        "action": "rollback",
        "version": args.version,
        "target_env": args.target_env,
        "reason": args.reason,
        "timestamp": datetime.now(UTC).isoformat(),
        "artifact_path": str(registry.storage_path / f"{args.version}.json"),
        "metrics": metadata.get("metrics"),
    }

    if args.dry_run:
        print(json.dumps(entry, indent=2, ensure_ascii=False))
        return 0

    log_path = _append_deployment_log(entry)
    print(json.dumps({"status": "rolled-back", "log": str(log_path)}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
