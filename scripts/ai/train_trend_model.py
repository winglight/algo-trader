#!/usr/bin/env python3
"""Utility script for launching trend probability training runs and diagnostics."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, MutableMapping
from uuid import uuid4
from urllib import request as urllib_request
from urllib.error import URLError

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ai.training.combination import CombinationEngine
from src.ai.training.trainer import PredictionResult
from src.ai_model_ops import dependencies
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.runtime.training_runner import TrainingResult, TrainingRunner, default_training_stages
from src.ai_model_ops.runtime.job_logger import JobStageLogger
from src.ai.trend_probability.registry import TrendModelRegistry


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Trend probability model utilities")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # ------------------------------------------------------------------
    train_parser = subparsers.add_parser("train", help="Run a trend probability training job")
    train_parser.add_argument("--model", default="tft", help="Model identifier used for configuration lookups")
    train_parser.add_argument("--config", help="Explicit path to the model configuration file")
    train_parser.add_argument("--symbol", default="BTC-USDT", help="Trading pair to model.")
    train_parser.add_argument("--timeframe", default="1h", help="Candle timeframe identifier.")
    train_parser.add_argument("--rows", type=int, default=256, help="Number of synthetic rows when generating mock data")
    train_parser.add_argument("--start-at", default=None, help="Training window start timestamp (ISO-8601)")
    train_parser.add_argument("--end-at", default=None, help="Training window end timestamp (ISO-8601)")
    train_parser.add_argument("--job-id", default=None, help="Optional job identifier to reuse.")
    train_parser.add_argument("--output-dir", default="data/training_summaries", help="Directory where summaries should be written")
    train_parser.add_argument(
        "--use-ai-model-ops",
        action="store_true",
        help="Submit the job to the running AI Model Ops service instead of executing locally.",
    )
    train_parser.add_argument(
        "--api-url",
        default="http://localhost:8000/ai-model-ops/train_jobs",
        help="Endpoint used when --use-ai-model-ops is supplied.",
    )
    train_parser.add_argument("--dry-run", action="store_true", help="Render the resolved payload without executing stages")

    # ------------------------------------------------------------------
    ensemble_parser = subparsers.add_parser("ensemble", help="Preview ensemble combination outputs")
    ensemble_parser.add_argument(
        "--ensemble-config",
        required=True,
        help="Name or path of the ensemble configuration file located under config/ensembles.",
    )
    ensemble_parser.add_argument(
        "--predictions",
        help=textwrap.dedent(
            """Path to a JSON file containing a mapping of model names to prediction payloads.
            When omitted synthetic predictions are generated for demonstration purposes."""
        ).strip(),
    )
    ensemble_parser.add_argument("--horizon", type=int, default=12, help="Number of forecast points to synthesise when --predictions is omitted")

    # ------------------------------------------------------------------
    self_check_parser = subparsers.add_parser("self-check", help="Run a lightweight readiness self-check")
    self_check_parser.add_argument("--model", default="tft", help="Model identifier to validate")
    self_check_parser.add_argument("--config", help="Explicit path to the model configuration file")
    self_check_parser.add_argument("--ensemble-config", help="Optional ensemble definition to validate")
    self_check_parser.add_argument("--baseline-data", help="Path to baseline dataset for sanity checking")
    self_check_parser.add_argument("--candidate-data", help="Path to candidate dataset for sanity checking")
    self_check_parser.add_argument("--strict", action="store_true", help="Treat warnings as failures")

    return parser


def _collect_runtime_environment() -> Mapping[str, object]:
    info: dict[str, object] = {
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "cwd": str(Path.cwd()),
    }
    device_override = os.environ.get("TORCH_DEVICE")
    if device_override:
        info["torch_device_override"] = device_override
    try:
        import torch
    except Exception as exc:
        info["torch_available"] = False
        info["torch_error"] = f"{type(exc).__name__}: {exc}"
        return info

    info["torch_available"] = True
    info["torch_version"] = torch.__version__
    info["cuda_available"] = torch.cuda.is_available()
    info["cuda_version"] = getattr(torch.version, "cuda", None)
    if torch.cuda.is_available():
        device_count = torch.cuda.device_count()
        info["cuda_device_count"] = device_count
        if device_count:
            info["cuda_device_name"] = torch.cuda.get_device_name(0)
    return info


def _ensure_torch_ready() -> None:
    runtime = _collect_runtime_environment()
    print(json.dumps({"runtime": runtime}, indent=2, ensure_ascii=False))
    if not runtime.get("torch_available"):
        raise SystemExit(f"Torch import failed: {runtime.get('torch_error')}")


def _load_model_config(model: str, config_path: str | None) -> tuple[Mapping[str, Any], Path]:
    if config_path:
        path = Path(config_path)
    else:
        path = Path("config/models") / f"{model}.yaml"

    if not path.exists():
        raise FileNotFoundError(f"Model configuration not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}

    if not isinstance(data, Mapping):  # pragma: no cover - defensive guard
        raise TypeError(f"Configuration {path} must contain a mapping of parameters")

    return dict(data), path


def _parse_datetime_argument(value: str | None, *, label: str) -> datetime | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise SystemExit(f"Invalid {label} value: {value}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _build_training_payload(
    args: argparse.Namespace,
    model_config: Mapping[str, Any],
    *,
    job_id: str,
) -> Mapping[str, Any]:
    now = datetime.now(UTC)
    start_at = _parse_datetime_argument(args.start_at, label="start-at") or (now - timedelta(days=7))
    end_at = _parse_datetime_argument(args.end_at, label="end-at") or now
    if start_at > end_at:
        raise SystemExit("start-at must be earlier than end-at")

    synthetic_rows = int(model_config.get("synthetic_rows", args.rows))
    timeframe = str(model_config.get("timeframe", args.timeframe))
    symbol = str(model_config.get("symbol", args.symbol))

    raw_models = model_config.get("models", (args.model,))
    if raw_models is None:
        models = (args.model,)
    elif isinstance(raw_models, str):
        models = (raw_models,)
    elif isinstance(raw_models, (list, tuple)):
        models = tuple(str(item) for item in raw_models)
    else:
        models = (args.model,)

    request_payload: MutableMapping[str, Any] = {
        "symbol": symbol,
        "timeframe": timeframe,
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
        "features": ["price", "volume", "returns"],
        "synthetic_rows": synthetic_rows,
        "models": models,
        "metadata": {
            "initiator": "train_trend_model_cli",
            "job_id": job_id,
            "config_source": model_config.get("name", args.model),
        },
    }

    for key in ("fusion", "ensemble", "rl", "risk", "model_parameters"):
        value = model_config.get(key)
        if value is not None:
            request_payload[key] = value

    if "ensemble" not in request_payload and model_config.get("ensemble_config"):
        request_payload["ensemble"] = {"config": model_config["ensemble_config"]}

    request_payload["model_parameters"] = dict(model_config)
    return request_payload


def _submit_via_api(api_url: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(api_url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib_request.urlopen(req) as response:
            body = response.read().decode("utf-8")
    except URLError as exc:  # pragma: no cover - environment dependent
        raise SystemExit(f"Failed to submit job to AI Model Ops service: {exc}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {"raw_response": body}


def _initialise_logger(job_id: str) -> tuple[logging.Logger, Path]:
    log_dir = Path("logs/training")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{job_id}.log"
    logger = logging.getLogger(f"train_trend_model.{job_id}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = logging.FileHandler(log_path, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger, log_path


def _run_locally(
    payload: Mapping[str, Any],
    *,
    job_id: str,
    logger: logging.Logger,
) -> tuple[TrainingResult, TrendModelRegistry]:
    settings = dependencies.get_settings()
    event_publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=dependencies.get_event_publisher().backend,
    )
    registry = TrendModelRegistry.from_settings(settings)
    stages = default_training_stages(settings=settings, event_publisher=event_publisher, registry=registry)
    checkpoint_manager = CheckpointManager(Path(settings.artifact_base_path))
    stage_logger = JobStageLogger(
        log_dir=Path("logs/ai_model_ops"),
        artifact_dir=Path(settings.artifact_base_path),
    )
    runner = TrainingRunner(
        stages=stages,
        checkpoint_manager=checkpoint_manager,
        event_publisher=event_publisher,
        job_type="training",
        stage_logger=stage_logger,
    )

    logger.info("Starting training job %s with payload: %s", job_id, json.dumps(payload, sort_keys=True))
    result = runner.execute(job_id, payload)
    for stage_name, stage_output in result.stage_outputs.items():
        logger.info("Stage %s completed with output: %s", stage_name, json.dumps(stage_output, sort_keys=True))
    logger.info("Training job %s completed", job_id)
    return result, registry


def _write_training_summary(
    *,
    job_id: str,
    model: str,
    config_path: Path,
    payload: Mapping[str, Any],
    stages: Mapping[str, Mapping[str, Any]],
    registry: TrendModelRegistry | None,
    output_dir: Path,
    log_path: Path,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)

    evaluation = stages.get("evaluation", {})
    version = evaluation.get("model_version") or evaluation.get("version")
    metrics = {
        key: value
        for key, value in evaluation.items()
        if isinstance(value, (int, float))
    }
    artifact_path = evaluation.get("artifact_path")
    if version and registry is not None:
        record = registry.get_version(registry.default_model_name, str(version))
        if record and record.metadata:
            artifact_path = artifact_path or record.metadata.get("artifact_path")
        if artifact_path is None:
            artifact_path = str(registry.artifact_base_path / registry.default_model_name / str(version))

    hyperparameters = payload.get("hyperparameters") or payload.get("model_parameters") or {}
    if not isinstance(hyperparameters, Mapping):
        hyperparameters = {}

    summary = {
        "job_id": job_id,
        "model": model,
        "config_path": str(config_path),
        "requested_at": datetime.now(UTC).isoformat(),
        "payload": payload,
        "stages": stages,
        "evaluation_metrics": metrics,
        "hyperparameters": dict(hyperparameters),
        "log_path": str(log_path),
        "registered_model": {
            "version": version,
            "metrics": metrics,
            "artifact_path": artifact_path,
        },
        "artifacts": {
            "artifact_path": artifact_path,
            "evaluation_artifact_path": evaluation.get("artifact_path"),
        },
    }

    summary_path = output_dir / f"training_summary_{job_id}.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary_path


def _generate_synthetic_predictions(models: Iterable[str], horizon: int) -> Mapping[str, PredictionResult]:
    synthetic: dict[str, PredictionResult] = {}
    base = 0.45
    step = 0.05
    for index, model_name in enumerate(models):
        predictions = [base + (index * step) + (idx * 0.01) for idx in range(horizon)]
        confidence = 0.6 + (index * 0.05)
        synthetic[model_name] = PredictionResult(model=model_name, predictions=predictions, confidence=confidence)
    return synthetic


def _load_prediction_payload(path: Path) -> Mapping[str, PredictionResult]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise TypeError("Prediction payload must be a mapping of model name to outputs")

    results: dict[str, PredictionResult] = {}
    for name, item in payload.items():
        predictions: Iterable[float]
        confidence = None
        probabilities = None
        artifacts: Mapping[str, Any] = {}

        if isinstance(item, Mapping):
            predictions = item.get("predictions") or item.get("values") or []
            probabilities = item.get("probabilities")
            confidence = item.get("confidence")
            artifacts = item.get("artifacts") or {}
        else:
            predictions = item

        if not isinstance(predictions, Iterable):
            raise TypeError(f"Predictions for model {name!r} must be iterable")

        results[str(name).lower()] = PredictionResult(
            model=str(name).lower(),
            predictions=list(predictions),
            probabilities=list(probabilities) if isinstance(probabilities, Iterable) else None,
            confidence=float(confidence) if confidence is not None else None,
            artifacts=dict(artifacts) if isinstance(artifacts, Mapping) else {},
        )
    return results


def _handle_train(args: argparse.Namespace) -> int:
    _ensure_torch_ready()
    model_config, config_path = _load_model_config(args.model, args.config)
    job_id = args.job_id or str(uuid4())
    payload = _build_training_payload(args, model_config, job_id=job_id)

    if args.dry_run:
        print(json.dumps({"job_id": job_id, "payload": payload}, indent=2))
        return 0

    if args.use_ai_model_ops:
        response = _submit_via_api(args.api_url, payload)
        print(json.dumps({"job_id": job_id, "response": response}, indent=2))
        return 0

    logger, log_path = _initialise_logger(job_id)
    try:
        result, registry = _run_locally(payload, job_id=job_id, logger=logger)
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    output_dir = Path(args.output_dir)
    summary_path = _write_training_summary(
        job_id=job_id,
        model=args.model,
        config_path=config_path,
        payload=payload,
        stages=result.stage_outputs,
        registry=registry,
        output_dir=output_dir,
        log_path=log_path,
    )

    print(json.dumps({"job_id": job_id, "summary_path": str(summary_path)}, indent=2))
    return 0


def _handle_ensemble(args: argparse.Namespace) -> int:
    engine = CombinationEngine()
    config_identifier = args.ensemble_config

    if args.predictions:
        prediction_path = Path(args.predictions)
        if not prediction_path.exists():
            raise SystemExit(f"Prediction payload not found: {prediction_path}")
        prediction_cache = _load_prediction_payload(prediction_path)
    else:
        # Provide synthetic predictions for the most common models in the config
        config = engine.load_config(config_identifier)
        weights = config.get("weights") or {}
        models = tuple(str(name).lower() for name in weights) or ("tft", "informer", "lightgbm")
        prediction_cache = _generate_synthetic_predictions(models, args.horizon)

    combination = engine.combine(prediction_cache, config_identifier)
    print(json.dumps(combination.as_mapping(), indent=2, ensure_ascii=False))
    return 0


def _handle_self_check(args: argparse.Namespace) -> int:
    checks: list[dict[str, object]] = []
    status_ok = True

    def record(name: str, status: str, details: object | None = None) -> None:
        nonlocal status_ok
        checks.append({"check": name, "status": status, "details": details})
        if status not in {"ok", "skip"}:
            status_ok = False

    try:
        model_config, config_path = _load_model_config(args.model, args.config)
    except Exception as exc:  # pragma: no cover - defensive guard
        record("model_config", "error", str(exc))
        model_config = {}
        config_path = Path(args.config or args.model)
    else:
        record("model_config", "ok", {"path": str(config_path), "keys": sorted(model_config)})

    try:
        settings = dependencies.get_settings()
        registry = TrendModelRegistry.from_settings(settings)
    except Exception as exc:  # pragma: no cover - dependency failure is surfaced to the caller
        record("dependencies", "error", str(exc))
        registry = None
    else:
        record(
            "dependencies",
            "ok",
            {
                "artifact_base_path": settings.artifact_base_path,
                "registry_storage": str(registry.artifact_base_path) if registry else None,
            },
        )

    if args.ensemble_config:
        engine = CombinationEngine()
        try:
            config = engine.load_config(args.ensemble_config)
        except Exception as exc:  # pragma: no cover - defensive guard
            record("ensemble_config", "error", str(exc))
        else:
            record("ensemble_config", "ok", {"strategy": config.get("strategy"), "weights": config.get("weights")})
    else:
        record("ensemble_config", "skip", "No ensemble config provided")

    for label, dataset_path in {"baseline": args.baseline_data, "candidate": args.candidate_data}.items():
        if not dataset_path:
            record(f"dataset_{label}", "skip", "not provided")
            continue
        path = Path(dataset_path)
        if path.exists():
            record(f"dataset_{label}", "ok", {"path": str(path), "size_bytes": path.stat().st_size})
        else:
            record(f"dataset_{label}", "error", f"dataset path not found: {path}")

    result_payload = {
        "checks": checks,
        "timestamp": datetime.now(UTC).isoformat(),
        "strict": args.strict,
    }

    print(json.dumps(result_payload, indent=2, ensure_ascii=False))
    if args.strict:
        return 0 if status_ok else 1
    return 0


def main() -> int:
    parser = _build_argument_parser()
    args = parser.parse_args()

    if args.command == "train":
        return _handle_train(args)
    if args.command == "ensemble":
        return _handle_ensemble(args)
    if args.command == "self-check":
        return _handle_self_check(args)
    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
