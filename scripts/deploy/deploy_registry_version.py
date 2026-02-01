#!/usr/bin/env python3
"""Promote a registered trend probability model version to a target environment."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Mapping

from src.ai_model_ops import dependencies
from src.ai.trend_probability.registry import TrendModelRegistry


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deploy a registered trend probability model")
    parser.add_argument("--version", required=True, help="Registry version identifier to deploy")
    parser.add_argument("--target-env", default="staging", help="Deployment environment label")
    parser.add_argument("--notes", help="Optional free-form notes recorded alongside the deployment")
    parser.add_argument("--dry-run", action="store_true", help="Preview the deployment without mutating state")
    return parser


def _load_version_metadata(
    registry: TrendModelRegistry,
    *,
    model_name: str,
    version: str,
) -> Mapping[str, object]:
    record = registry.get_version(model_name, version)
    if record is None:
        raise FileNotFoundError(f"Version '{version}' not found in registry for {model_name}")
    metadata: dict[str, object] = {}
    if record.metadata:
        metadata.update(record.metadata)
    metadata["metrics"] = dict(record.metrics)
    metadata["job_id"] = record.job_id
    metadata["version"] = record.version
    return metadata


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
    model_name = registry.default_model_name
    metadata = _load_version_metadata(registry, model_name=model_name, version=args.version)
    artifact_path = (
        metadata.get("artifact_path")
        or metadata.get("artifact_uri")
        or metadata.get("source")
    )

    entry = {
        "action": "deploy",
        "version": args.version,
        "target_env": args.target_env,
        "notes": args.notes,
        "timestamp": datetime.now(UTC).isoformat(),
        "model_name": model_name,
        "artifact_path": artifact_path,
        "metrics": metadata.get("metrics"),
    }

    if args.dry_run:
        print(json.dumps(entry, indent=2, ensure_ascii=False))
        return 0

    log_path = _append_deployment_log(entry)
    print(json.dumps({"status": "deployed", "log": str(log_path)}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
