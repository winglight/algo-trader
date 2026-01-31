"""Training orchestration primitives used by Celery tasks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, MutableMapping, Optional, Sequence

from .checkpoint import CheckpointManager
from .event_publisher import StructuredEventPublisher

from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai.trend_probability.registry import TrendModelRegistry


StageHandler = Callable[[str, Mapping[str, object], CheckpointManager], Mapping[str, object]]


@dataclass(frozen=True)
class StageDefinition:
    """Configuration describing a single training stage."""

    name: str
    handler: StageHandler


@dataclass(frozen=True)
class TrainingResult:
    """Result returned after a training or optimization job completes."""

    job_id: str
    job_type: str
    stage_outputs: Mapping[str, Mapping[str, object]]


class TrainingRunner:
    """Executes a series of stage handlers while persisting checkpoints."""

    def __init__(
        self,
        *,
        stages: Sequence[StageDefinition],
        checkpoint_manager: CheckpointManager,
        event_publisher: StructuredEventPublisher,
        job_type: str = "training",
    ) -> None:
        if not stages:
            raise ValueError("TrainingRunner requires at least one stage")
        self._stages = tuple(stages)
        self._checkpoint_manager = checkpoint_manager
        self._event_publisher = event_publisher
        self._job_type = job_type

    @property
    def stages(self) -> Sequence[StageDefinition]:
        return self._stages

    def execute(self, job_id: str, request: Mapping[str, object]) -> TrainingResult:
        """Execute the training plan from scratch."""

        self._checkpoint_manager.reset(job_id)
        return self._run(job_id, request, resume=False)

    def resume_from_checkpoint(self, job_id: str, request: Mapping[str, object]) -> TrainingResult:
        """Resume training using persisted checkpoint metadata."""

        return self._run(job_id, request, resume=True)

    def _run(self, job_id: str, request: Mapping[str, object], *, resume: bool) -> TrainingResult:
        completed_stages = {
            checkpoint.stage for checkpoint in self._checkpoint_manager.get_completed_stages(job_id)
        }
        stage_outputs: MutableMapping[str, Mapping[str, object]] = {}

        try:
            for stage in self._stages:
                if resume and stage.name in completed_stages:
                    metadata = self._checkpoint_manager.get_stage_metadata(job_id, stage.name) or {}
                    stage_outputs[stage.name] = dict(metadata)
                    continue

                self._event_publisher.publish_progress(
                    job_id,
                    stage=stage.name,
                    status="running",
                    job_type=self._job_type,
                )

                result = stage.handler(job_id, request, self._checkpoint_manager)
                self._checkpoint_manager.mark_stage_complete(job_id, stage.name, result)
                stage_outputs[stage.name] = dict(result)

                self._event_publisher.publish_progress(
                    job_id,
                    stage=stage.name,
                    status="completed",
                    job_type=self._job_type,
                    extra=result,
                )
        except Exception as exc:  # pragma: no cover - exercised via failure tests
            self._event_publisher.publish_progress(
                job_id,
                stage=stage.name,
                status="failed",
                job_type=self._job_type,
                extra={"error": str(exc)},
            )
            self._event_publisher.publish_result(
                job_id,
                status="failed",
                job_type=self._job_type,
                result={"error": str(exc)},
            )
            raise

        training_result = TrainingResult(job_id=job_id, job_type=self._job_type, stage_outputs=dict(stage_outputs))
        self._event_publisher.publish_result(job_id, status="succeeded", job_type=self._job_type, result=training_result.stage_outputs)
        return training_result


def default_training_stages(
    *,
    settings: AiModelOpsSettings,
    event_publisher: StructuredEventPublisher,
    registry: Optional[TrendModelRegistry] = None,
) -> Iterable[StageDefinition]:
    """Construct the default trend probability training stages."""

    resolved_registry = registry or TrendModelRegistry.from_settings(settings)
    from src.ai.trend_probability.training.trainer import Trainer

    trainer = Trainer.from_settings(
        settings,
        event_publisher=event_publisher,
        registry=resolved_registry,
    )
    return trainer.build_stage_definitions()


def default_optimize_stages() -> Iterable[StageDefinition]:
    """Return optimization stages for the placeholder workflow."""

    return (
        StageDefinition(
            name="search_space_expansion",
            handler=lambda job_id, request, _: {
                "dimensions": len(request.get("search_space", {})),
                "algorithm": request.get("algorithm", "bayesian"),
            },
        ),
        StageDefinition(
            name="candidate_evaluation",
            handler=lambda job_id, request, _: {
                "trials": request.get("num_trials", 0),
            },
        ),
    )

