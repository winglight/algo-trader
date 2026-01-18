#!/usr/bin/env python3
"""Execute end-to-end model pipelines described via YAML manifests."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, MutableMapping, Sequence

import yaml


DEFAULT_PIPELINE_PATH = Path("pipelines/minute_models.yaml")
PIPELINE_RUN_DIR = Path("pipeline_runs")
PIPELINE_LOG_DIR = Path("logs/pipeline")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a model operations pipeline")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_PIPELINE_PATH),
        help="Path to the pipeline configuration YAML file",
    )
    parser.add_argument("--dry-run", action="store_true", help="Render the execution plan without running commands")
    parser.add_argument(
        "--stop-on-failure",
        action="store_true",
        help="Abort immediately when a step fails. When disabled the pipeline records failures and continues.",
    )
    return parser


def _load_pipeline_config(path: Path) -> Mapping[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Pipeline configuration not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}

    if not isinstance(payload, Mapping):
        raise TypeError("Pipeline configuration must be a mapping")

    steps = payload.get("steps")
    if not isinstance(steps, Sequence) or not steps:
        raise ValueError("Pipeline configuration requires a non-empty 'steps' list")

    for step in steps:
        if not isinstance(step, Mapping):
            raise TypeError("Each pipeline step must be a mapping")
        if "name" not in step:
            raise ValueError("Each pipeline step must define a 'name'")

    return payload


def _initialise_logger(run_id: str) -> tuple[logging.Logger, Path]:
    PIPELINE_LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = PIPELINE_LOG_DIR / f"{run_id}.log"
    logger = logging.getLogger(f"run_model_pipeline.{run_id}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(console)
    return logger, log_path


def _resolve_command(step: Mapping[str, Any]) -> tuple[list[str], bool]:
    if "command" in step:
        return ["/bin/sh", "-c", str(step["command"])], True

    script = step.get("script")
    if not script:
        raise ValueError(f"Step '{step.get('name')}' must provide either 'command' or 'script'")

    args = step.get("args")
    if args is None:
        cmd_args: list[str] = []
    elif isinstance(args, Sequence):
        cmd_args = [str(item) for item in args]
    else:
        raise TypeError(f"Step '{step.get('name')}' args must be a sequence")

    script_path = Path(script)
    if script_path.suffix == ".py":
        command = [sys.executable, str(script_path)] + cmd_args
    else:
        command = [str(script_path)] + cmd_args
    return command, False


def _execute_step(
    step: Mapping[str, Any],
    *,
    dry_run: bool,
    logger: logging.Logger,
) -> Mapping[str, Any]:
    name = str(step.get("name"))
    command, shell_invocation = _resolve_command(step)
    env_overrides = {str(key): str(value) for key, value in (step.get("env") or {}).items()}
    env = os.environ.copy()
    env.update(env_overrides)

    logger.info("[%s] %s", name, "Dry run" if dry_run else "Executing")
    logger.info("[%s] Command: %s", name, shlex.join(command))
    if env_overrides:
        logger.info("[%s] Environment overrides: %s", name, env_overrides)

    started = datetime.now(UTC)

    if dry_run:
        return {
            "name": name,
            "status": "skipped",
            "reason": "dry-run",
            "command": command,
            "started_at": started.isoformat(),
        }

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:  # pragma: no cover - OS dependent
        logger.error("[%s] Failed to start command: %s", name, exc)
        return {
            "name": name,
            "status": "failed",
            "error": str(exc),
            "command": command,
            "started_at": started.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
        }

    finished = datetime.now(UTC)
    success = completed.returncode == 0

    if success:
        logger.info("[%s] Completed successfully", name)
    else:
        logger.error("[%s] Failed with return code %s", name, completed.returncode)
        if completed.stderr:
            logger.error("[%s] stderr: %s", name, completed.stderr.strip())

    return {
        "name": name,
        "status": "succeeded" if success else "failed",
        "return_code": completed.returncode,
        "stdout": completed.stdout.strip() if completed.stdout else "",
        "stderr": completed.stderr.strip() if completed.stderr else "",
        "command": command,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "shell": shell_invocation,
    }


def _run_pipeline(
    config_path: Path,
    *,
    dry_run: bool,
    stop_on_failure: bool,
) -> Mapping[str, Any]:
    config = _load_pipeline_config(config_path)
    pipeline_name = str(config.get("name", config_path.stem))
    run_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}_{pipeline_name}"
    logger, log_path = _initialise_logger(run_id)

    logger.info("Starting pipeline '%s' (config: %s)", pipeline_name, config_path)
    steps: Sequence[Mapping[str, Any]] = config.get("steps", [])

    PIPELINE_RUN_DIR.mkdir(parents=True, exist_ok=True)
    report: MutableMapping[str, Any] = {
        "pipeline": pipeline_name,
        "config": str(config_path),
        "started_at": datetime.now(UTC).isoformat(),
        "steps": [],
        "log_path": str(log_path),
        "dry_run": dry_run,
    }

    for step in steps:
        result = _execute_step(step, dry_run=dry_run, logger=logger)
        report["steps"].append(result)
        if not dry_run and result.get("status") == "failed" and stop_on_failure:
            logger.error("Stopping pipeline due to failure in step '%s'", step.get("name"))
            break

    report["finished_at"] = datetime.now(UTC).isoformat()
    summary_path = PIPELINE_RUN_DIR / f"{run_id}.json"
    summary_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("Pipeline report written to %s", summary_path)

    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    report = _run_pipeline(config_path, dry_run=args.dry_run, stop_on_failure=args.stop_on_failure)
    print(json.dumps({"pipeline": report.get("pipeline"), "summary": report.get("log_path")}, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
