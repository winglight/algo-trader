"""Command line utility to execute the strategy trainer pipeline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping, MutableMapping, Sequence
from uuid import uuid4

from src.ai.training.combination import CombinationEngine
from src.ai.training.stages.lightgbm_stage import LightGBMStage
from src.ai.training.stages.tft_stage import TFTStage
from src.ai.training.trainer import Trainer
from src.ai_model_ops.runtime.checkpoint import CheckpointManager

_STAGE_REGISTRY = {
    "lightgbm": LightGBMStage,
    "tft": TFTStage,
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Execute the strategy trainer pipeline")
    parser.add_argument("--job-id", default=None, help="Optional job identifier override")
    parser.add_argument(
        "--models",
        nargs="*",
        default=["lightgbm"],
        help="Predictive models to execute. Supported: lightgbm, tft",
    )
    parser.add_argument("--episodes", type=int, default=3, help="Number of RL episodes to run")
    parser.add_argument(
        "--algorithm",
        default="apex",
        choices=["apex", "sac"],
        help="RL algorithm to execute",
    )
    parser.add_argument(
        "--payload",
        type=Path,
        default=None,
        help="Optional path to a JSON payload overriding generated defaults",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path where the training summary should be written",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("data/artifacts"),
        help="Directory where stage artifacts should be persisted",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path("config/models"),
        help="Directory containing model configuration files",
    )
    parser.add_argument(
        "--ensemble-config-dir",
        type=Path,
        default=Path("config/ensembles"),
        help="Directory containing ensemble configuration files",
    )
    return parser


def _build_default_payload(models: Sequence[str], *, episodes: int, algorithm: str) -> Mapping[str, Any]:
    common_series = [round(0.1 * index, 4) for index in range(40)]
    lightgbm_dataset = {
        "features": [[float(index), float(index) * 0.1] for index in range(6)],
        "labels": [round(0.05 * index, 4) for index in range(6)],
        "feature_names": ["trend", "volatility"],
    }
    payload: MutableMapping[str, Any] = {
        "models": list(models),
        "data": {
            "common": common_series,
            "lightgbm": lightgbm_dataset,
        },
        "rl": {"episodes": episodes, "algorithm": algorithm},
        "risk": {
            "metrics": {
                "max_drawdown": 0.04,
                "volatility": 0.12,
                "sharpe": 1.4,
            }
        },
    }
    return payload


def _load_payload(args: argparse.Namespace) -> Mapping[str, Any]:
    if args.payload is not None:
        data = json.loads(args.payload.read_text(encoding="utf-8"))
        if not isinstance(data, Mapping):
            raise SystemExit("Payload JSON must be a mapping")
        return data
    return _build_default_payload(args.models, episodes=args.episodes, algorithm=args.algorithm)


def run(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    payload = _load_payload(args)
    artifacts_dir = Path(args.artifacts_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    predictive_factories = {}
    for name in args.models:
        key = name.lower()
        stage_cls = _STAGE_REGISTRY.get(key)
        if stage_cls is None:
            raise SystemExit(f"Unsupported model '{name}'. Available: {', '.join(sorted(_STAGE_REGISTRY))}")
        predictive_factories[key] = lambda cls=stage_cls: cls(
            config_dir=args.config_dir,
            artifacts_dir=artifacts_dir,
        )

    engine = CombinationEngine(config_dir=args.ensemble_config_dir)
    trainer = Trainer(
        predictive_stage_factories=predictive_factories,
        combination_engine=engine,
        rl_artifacts_dir=artifacts_dir / "rl",
    )

    job_id = args.job_id or str(uuid4())
    checkpoint_manager = CheckpointManager(artifacts_dir / "checkpoints")
    results = trainer.start_training(job_id, payload, checkpoint_manager)
    summary = {"job_id": job_id, "stages": results}

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    else:
        print(json.dumps(summary, indent=2))
    return 0


def main() -> None:  # pragma: no cover - thin wrapper
    run()


__all__ = ["run", "main"]
