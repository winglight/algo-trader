"""Hyper-parameter search pipeline for trend probability training."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import List, Mapping, MutableMapping, Optional, Sequence

from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from .training_pipeline import TrainingPipeline
from src.ai_model_ops.metrics import record_job_run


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
    ) -> None:
        self._settings = settings
        self._checkpoint_manager = checkpoint_manager
        self._event_publisher = event_publisher
        self._training_pipeline = training_pipeline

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
        algorithm = str(request.get("algorithm") or self._settings.default_hyperparam_algorithm)
        search_space = self._normalise_search_space(request.get("search_space", {}))
        candidates = self._expand_candidates(search_space)
        if not candidates:
            candidates = [dict()]

        total_candidates = len(candidates)
        requested_trials = int(request.get("num_trials", 0))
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

    def _normalise_search_space(self, raw: object) -> Mapping[str, Sequence[object]]:
        if not isinstance(raw, Mapping):
            return {}
        normalised: MutableMapping[str, Sequence[object]] = {}
        for key, value in raw.items():
            if isinstance(value, Mapping) and "values" in value:
                sequence = value.get("values")
            else:
                sequence = value
            if isinstance(sequence, Sequence) and not isinstance(sequence, (str, bytes)):
                normalised[key] = list(sequence)
            else:
                normalised[key] = [sequence]
        return normalised

    def _expand_candidates(self, search_space: Mapping[str, Sequence[object]]) -> List[Mapping[str, object]]:
        if not search_space:
            return []
        keys = sorted(search_space.keys())
        values = [tuple(search_space[key]) for key in keys]
        combinations = itertools.product(*values) if values else []
        candidates: List[Mapping[str, object]] = []
        for combination in combinations:
            candidate = {key: combination[idx] for idx, key in enumerate(keys)}
            candidates.append(candidate)
        return candidates

    def _score_candidate(self, candidate: Mapping[str, object], request: Mapping[str, object]) -> float:
        base = float(request.get("baseline_score", 0.0))
        score = base
        for key in sorted(candidate.keys()):
            score += self._coerce_value(candidate[key])
        return score

    def _coerce_value(self, value: object) -> float:
        if isinstance(value, bool):
            return 1.0 if value else 0.0
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            return float(sum(ord(ch) for ch in value) % 100) / 100.0
        return 0.0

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

