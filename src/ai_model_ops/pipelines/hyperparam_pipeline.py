"""Hyper-parameter search pipeline for trend probability training."""

from __future__ import annotations

import itertools
import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, MutableMapping, Optional, Sequence

from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.runtime.job_logger import JobStageLogger
from .training_pipeline import TrainingPipeline
from src.ai_model_ops.metrics import record_job_run
from src.ai_model_ops import schemas
from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit
from ati_shared_sdk.common.predictive_models.config import BNNConfig, TrainingLoopConfig


@dataclass(frozen=True)
class HyperparameterTrial:
    """Represents a single evaluated hyper-parameter configuration."""

    index: int
    parameters: Mapping[str, object]
    score: float

    def to_mapping(self) -> Mapping[str, object]:
        return {
            "index": self.index,
            "parameters": dict(self.parameters),
            "score": self.score,
        }


@dataclass(frozen=True)
class HyperparameterSearchResult:
    """Aggregated result emitted once the hyper-parameter search finishes."""

    job_id: str
    algorithm: str
    best_parameters: Mapping[str, object]
    best_score: float
    trials: Sequence[HyperparameterTrial]

    def to_mapping(self) -> Mapping[str, object]:
        return {
            "job_id": self.job_id,
            "algorithm": self.algorithm,
            "best_parameters": dict(self.best_parameters),
            "best_score": self.best_score,
            "trials": [trial.to_mapping() for trial in self.trials],
        }


class HyperparameterPipeline:
    """Executes deterministic hyper-parameter searches with checkpointing."""

    def __init__(
        self,
        *,
        settings: AiModelOpsSettings,
        checkpoint_manager: CheckpointManager,
        event_publisher: StructuredEventPublisher,
        training_pipeline: Optional[TrainingPipeline] = None,
        stage_logger: JobStageLogger | None = None,
    ) -> None:
        self._settings = settings
        self._checkpoint_manager = checkpoint_manager
        self._event_publisher = event_publisher
        self._training_pipeline = training_pipeline
        self._stage_logger = stage_logger or JobStageLogger(
            log_dir=Path("logs/ai_model_ops"),
            artifact_dir=Path(settings.artifact_base_path),
        )

    def run(self, job_id: str, request: Mapping[str, object]) -> HyperparameterSearchResult:
        """Execute a search from scratch."""

        return self._execute(job_id, request, resume=False)

    def resume(self, job_id: str, request: Mapping[str, object]) -> HyperparameterSearchResult:
        """Resume a paused or interrupted search."""

        return self._execute(job_id, request, resume=True)

    # Internal helpers --------------------------------------------------
    def _execute(
        self,
        job_id: str,
        request: Mapping[str, object],
        *,
        resume: bool,
    ) -> HyperparameterSearchResult:
        with record_job_run("optimize"):
            return self._run_internal(job_id, request, resume=resume)

    def _run_internal(
        self,
        job_id: str,
        request: Mapping[str, object],
        *,
        resume: bool,
    ) -> HyperparameterSearchResult:
        model_key = None
        if isinstance(request, Mapping):
            model_key = request.get("model_key") or request.get("modelKey") or request.get("model")
        if self._stage_logger is not None:
            self._stage_logger.log_stage_start(
                job_id=job_id,
                stage="hyperparam",
                job_type="optimize",
                model_key=str(model_key) if model_key else None,
            )

        def _execute_internal() -> HyperparameterSearchResult:
            algorithm = str(request.get("algorithm") or self._settings.default_hyperparam_algorithm)
            search_space = self._normalise_search_space(request.get("search_space", {}))
            requested_trials = int(request.get("num_trials", 0))
            seed = int(request.get("seed", 42))
            candidates = self._expand_candidates(
                search_space,
                algorithm=algorithm,
                num_trials=requested_trials,
                seed=seed,
            )
            if not candidates:
                candidates = [dict()]

            total_candidates = len(candidates)
            max_trials = total_candidates if requested_trials <= 0 else min(requested_trials, total_candidates)
            metadata = self._checkpoint_manager.get_stage_metadata(job_id, "hyperparam") if resume else None

            completed_trials, best_score, best_parameters, trials = self._restore_state(metadata)
            start_index = min(completed_trials, max_trials)

            if start_index == 0:
                self._event_publisher.publish_progress(
                    job_id,
                    stage="hyperparam",
                    status="running",
                    extra={"algorithm": algorithm, "total_trials": max_trials},
                    job_type="optimize",
                )
            elif resume:
                self._event_publisher.publish_progress(
                    job_id,
                    stage="hyperparam",
                    status="running",
                    extra={
                        "algorithm": algorithm,
                        "total_trials": max_trials,
                        "completed_trials": start_index,
                    },
                    job_type="optimize",
                )

            for index in range(start_index, max_trials):
                candidate = candidates[index]
                trial_number = index + 1
                self._event_publisher.publish_progress(
                    job_id,
                    stage="hyperparam",
                    status="update",
                    extra={
                        "algorithm": algorithm,
                        "trial": trial_number,
                        "total_trials": max_trials,
                        "parameters": dict(candidate),
                    },
                    job_type="optimize",
                )
                score = self._score_candidate(candidate, request)
                trial = HyperparameterTrial(index=trial_number, parameters=dict(candidate), score=score)
                trials.append(trial)
                if best_score is None or score > best_score:
                    best_score = score
                    best_parameters = dict(candidate)

                self._persist_state(
                    job_id,
                    algorithm,
                    trials,
                    best_score,
                    best_parameters,
                    completed_trials=trial_number,
                    total_trials=max_trials,
                    completed=False,
                )

            if best_score is None:
                best_score = 0.0
                best_parameters = {}

            self._persist_state(
                job_id,
                algorithm,
                trials,
                best_score,
                best_parameters,
                completed_trials=max_trials,
                total_trials=max_trials,
                completed=True,
            )

            completion_payload = {
                "algorithm": algorithm,
                "best_score": best_score,
                "best_parameters": dict(best_parameters),
                "trials": [trial.to_mapping() for trial in trials],
            }
            self._event_publisher.publish_progress(
                job_id,
                stage="hyperparam",
                status="completed",
                extra=completion_payload,
                job_type="optimize",
            )

            result = HyperparameterSearchResult(
                job_id=job_id,
                algorithm=algorithm,
                best_parameters=dict(best_parameters),
                best_score=float(best_score),
                trials=tuple(trials),
            )
            self._event_publisher.publish_result(
                job_id,
                status="succeeded",
                result=result.to_mapping(),
                job_type="optimize",
            )

            training_request = self._build_training_request(request, best_parameters)
            if training_request and self._training_pipeline is not None:
                self._training_pipeline.run(job_id, training_request)
                # re-apply hyperparameter checkpoint as the training run resets the file
                self._persist_state(
                    job_id,
                    algorithm,
                    trials,
                    best_score,
                    best_parameters,
                    completed_trials=max_trials,
                    total_trials=max_trials,
                    completed=True,
                )

            return result

        try:
            result = _execute_internal()
        except Exception as exc:  # pragma: no cover - defensive logging
            if self._stage_logger is not None:
                self._stage_logger.log_stage_failed(
                    job_id=job_id,
                    stage="hyperparam",
                    job_type="optimize",
                    error=str(exc),
                    model_key=str(model_key) if model_key else None,
                )
            raise

        if self._stage_logger is not None:
            result_path = self._stage_logger.write_stage_result(
                job_id=job_id,
                stage="hyperparam",
                result=result.to_mapping(),
            )
            self._stage_logger.log_stage_complete(
                job_id=job_id,
                stage="hyperparam",
                job_type="optimize",
                model_key=str(model_key) if model_key else None,
                payload=result.to_mapping(),
                result_path=result_path,
            )

        return result

    def _normalise_search_space(self, raw: object) -> Mapping[str, object]:
        if not isinstance(raw, Mapping):
            return {}
        normalised: MutableMapping[str, object] = {}
        for key, value in raw.items():
            if isinstance(value, Mapping):
                normalised[key] = dict(value)
            else:
                normalised[key] = value
        return normalised

    def _expand_candidates(
        self,
        search_space: Mapping[str, object],
        *,
        algorithm: str,
        num_trials: int,
        seed: int,
    ) -> List[Mapping[str, object]]:
        if not search_space:
            return []
        if algorithm.lower() == "grid":
            keys = sorted(search_space.keys())
            values = [tuple(self._grid_values(search_space[key])) for key in keys]
            combinations = itertools.product(*values) if values else []
            candidates: List[Mapping[str, object]] = []
            for combination in combinations:
                candidate = {key: combination[idx] for idx, key in enumerate(keys)}
                candidates.append(candidate)
            return candidates

        trials = num_trials if num_trials > 0 else 10
        rng = random.Random(seed)
        candidates = []
        for _ in range(trials):
            candidate = {key: self._sample_value(rng, value) for key, value in search_space.items()}
            candidates.append(candidate)
        return candidates

    def _score_candidate(self, candidate: Mapping[str, object], request: Mapping[str, object]) -> float:
        from ati_shared_sdk.common.predictive_models.bnn import BNNModel

        loop_config = TrainingLoopConfig()
        fusion_config = self._extract_fusion_config(request)
        rng = random.Random(int(request.get("seed", loop_config.data_seed)))

        synthetic_rows = max(int(request.get("synthetic_rows", loop_config.synthetic_rows)), loop_config.minimum_rows)
        train_records = self._resolve_records(request, "train_records", synthetic_rows, rng=rng)
        validation_records = self._resolve_records(
            request,
            "validation_records",
            max(int(synthetic_rows * loop_config.validation_split), loop_config.minimum_rows // 2),
            rng=rng,
        )

        dataset_manager = DatasetManager.from_settings(self._settings)
        news_window = self._extract_news_signal_window(request)
        prepared_train = dataset_manager.prepare_split(
            train_records,
            DatasetSplit.TRAIN,
            fusion=fusion_config,
            news_signal_window=news_window,
        )
        prepared_val = dataset_manager.prepare_split(
            validation_records,
            DatasetSplit.VALIDATION,
            fusion=fusion_config,
            news_signal_window=news_window,
        )

        bnn_config = self._build_bnn_config(candidate, request)
        bnn_model = BNNModel(bnn_config)
        metrics = bnn_model.train(prepared_train, prepared_val)
        probabilities = bnn_model.predict(prepared_val)
        accuracy = self._evaluate_accuracy(probabilities, prepared_val)

        validation_loss = float(metrics.get("validation_loss", 0.0))
        score = accuracy - validation_loss
        return float(score)


    def _grid_values(self, value: object) -> Sequence[object]:
        if isinstance(value, Mapping):
            if "values" in value:
                values = value.get("values")
                if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                    return list(values)
                return [values]
            if "min" in value and "max" in value:
                minimum = float(value["min"])
                maximum = float(value["max"])
                steps = int(value.get("steps", 2))
                if steps <= 1:
                    return [minimum]
                step = (maximum - minimum) / (steps - 1)
                return [minimum + idx * step for idx in range(steps)]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return list(value)
        return [value]

    def _sample_value(self, rng: random.Random, value: object) -> object:
        if isinstance(value, Mapping):
            if "values" in value:
                candidates = value.get("values")
                if isinstance(candidates, Sequence) and not isinstance(candidates, (str, bytes)):
                    return rng.choice(list(candidates))
                return candidates
            if "min" in value and "max" in value:
                minimum = float(value["min"])
                maximum = float(value["max"])
                distribution = str(value.get("distribution", "uniform")).lower()
                if distribution == "log_uniform":
                    minimum = max(minimum, 1e-12)
                    maximum = max(maximum, minimum + 1e-12)
                    sample = math.exp(rng.uniform(math.log(minimum), math.log(maximum)))
                else:
                    sample = rng.uniform(minimum, maximum)
                dtype = str(value.get("type", value.get("dtype", "float"))).lower()
                if dtype in {"int", "integer"}:
                    return int(round(sample))
                return float(sample)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return rng.choice(list(value))
        return value

    def _resolve_records(
        self,
        request: Mapping[str, object],
        key: str,
        fallback_rows: int,
        *,
        rng: random.Random,
    ) -> Sequence[Mapping[str, object]]:
        explicit = request.get(key)
        if isinstance(explicit, Sequence) and explicit:
            return list(explicit)
        return self._generate_synthetic_records(fallback_rows, rng=rng)

    def _generate_synthetic_records(
        self,
        count: int,
        *,
        rng: random.Random,
    ) -> Sequence[Mapping[str, object]]:
        price = 100.0
        records = []
        for index in range(count):
            drift = rng.uniform(-1.5, 1.5)
            price = max(1.0, price + drift)
            open_price = price - drift * 0.25
            close_price = price + drift * 0.25
            high_price = max(open_price, close_price) + abs(drift) * 0.5
            low_price = min(open_price, close_price) - abs(drift) * 0.5
            records.append(
                {
                    "open": round(open_price, 6),
                    "high": round(high_price, 6),
                    "low": round(low_price, 6),
                    "close": round(close_price, 6),
                    "volume": round(1000 + abs(drift) * 25, 6),
                    "timestamp": index,
                }
            )
        return records

    def _evaluate_accuracy(
        self,
        probabilities: Sequence[float],
        validation_split: Sequence[Mapping[str, object]],
    ) -> float:
        if not probabilities:
            return 0.0
        returns = [float(row.get("return_rate", 0.0)) for row in validation_split[: len(probabilities)]]
        if not returns:
            returns = [0.0 for _ in probabilities]
        hits = 0
        for prob, realised in zip(probabilities, returns):
            if realised >= 0 and prob >= 0.5:
                hits += 1
            elif realised < 0 and prob < 0.5:
                hits += 1
        return hits / len(probabilities)

    def _build_bnn_config(self, candidate: Mapping[str, object], request: Mapping[str, object]) -> BNNConfig:
        feature_fields = request.get("feature_fields")
        if isinstance(feature_fields, Sequence) and feature_fields:
            fields = tuple(str(field) for field in feature_fields)
        else:
            fields = BNNConfig(input_size=6).feature_fields

        base = BNNConfig(
            input_size=len(fields),
            feature_fields=fields,
            seed=int(request.get("seed", 7)),
        )

        overrides: dict[str, Any] = {}
        for key, value in candidate.items():
            normalised_key = key
            if "." in key:
                prefix, suffix = key.split(".", 1)
                if prefix not in {"bnn", "model"}:
                    continue
                normalised_key = suffix
            if hasattr(base, normalised_key):
                overrides[normalised_key] = self._coerce_type(getattr(base, normalised_key), value)

        return BNNConfig(**{**base.__dict__, **overrides})

    def _coerce_type(self, reference: object, value: object) -> object:
        if isinstance(reference, bool):
            return bool(value)
        if isinstance(reference, int):
            try:
                return int(value)
            except (TypeError, ValueError):
                return reference
        if isinstance(reference, float):
            try:
                return float(value)
            except (TypeError, ValueError):
                return reference
        if isinstance(reference, tuple):
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                return tuple(value)
        return value

    def _extract_fusion_config(self, request: Mapping[str, object]) -> schemas.FusionConfig:
        fusion_payload = request.get("fusion")
        if isinstance(fusion_payload, schemas.FusionConfig):
            return fusion_payload
        if isinstance(fusion_payload, Mapping):
            return schemas.FusionConfig.model_validate(dict(fusion_payload))
        return schemas.FusionConfig()

    def _extract_news_signal_window(
        self, request: Mapping[str, object]
    ) -> Optional[Mapping[str, object]]:
        payload = request.get("news_signal_window") or request.get("newsSignalWindow")
        if isinstance(payload, schemas.NewsSignalWindow):
            return payload.model_dump()
        if isinstance(payload, Mapping):
            return dict(payload)
        return None

    def _restore_state(
        self,
        metadata: Optional[Mapping[str, object]],
    ) -> tuple[int, Optional[float], MutableMapping[str, object], List[HyperparameterTrial]]:
        if not metadata:
            return 0, None, {}, []
        completed_trials = int(metadata.get("completed_trials", 0))
        best_score = metadata.get("best_score")
        best_score_value: Optional[float]
        if best_score is None:
            best_score_value = None
        else:
            best_score_value = float(best_score)
        best_parameters: MutableMapping[str, object] = dict(metadata.get("best_parameters", {}))
        trials_metadata = metadata.get("trials", [])
        trials: List[HyperparameterTrial] = []
        if isinstance(trials_metadata, Sequence):
            for entry in trials_metadata:
                if not isinstance(entry, Mapping):
                    continue
                index = int(entry.get("index", len(trials) + 1))
                parameters = dict(entry.get("parameters", {}))
                score = float(entry.get("score", 0.0))
                trials.append(HyperparameterTrial(index=index, parameters=parameters, score=score))
        return completed_trials, best_score_value, best_parameters, trials

    def _persist_state(
        self,
        job_id: str,
        algorithm: str,
        trials: Sequence[HyperparameterTrial],
        best_score: Optional[float],
        best_parameters: Mapping[str, object],
        *,
        completed_trials: int,
        total_trials: int,
        completed: bool,
    ) -> None:
        metadata = {
            "algorithm": algorithm,
            "completed_trials": completed_trials,
            "total_trials": total_trials,
            "best_score": best_score,
            "best_parameters": dict(best_parameters),
            "trials": [trial.to_mapping() for trial in trials],
            "completed": completed,
        }
        self._checkpoint_manager.mark_stage_complete(job_id, "hyperparam", metadata)

    def _build_training_request(
        self,
        request: Mapping[str, object],
        best_parameters: Mapping[str, object],
    ) -> Optional[Mapping[str, object]]:
        training_request = request.get("training_request")
        if not isinstance(training_request, Mapping):
            return None
        merged: MutableMapping[str, object] = dict(training_request)
        if best_parameters:
            merged_hyperparams = dict(best_parameters)
            merged["hyperparameters"] = merged_hyperparams
        return dict(merged)
