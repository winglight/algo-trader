"""Training pipeline that wraps the default trend probability runner."""

from __future__ import annotations

from typing import Mapping, Optional
from pathlib import Path

from src.ai.trend_probability.registry import TrendModelRegistry

from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.runtime.training_runner import TrainingResult, TrainingRunner, default_training_stages
from src.ai_model_ops.runtime.job_logger import JobStageLogger
from src.ai_model_ops.metrics import record_job_run


class TrainingPipeline:
    """High-level orchestrator for executing or resuming training jobs."""

    def __init__(
        self,
        *,
        settings: AiModelOpsSettings,
        checkpoint_manager: CheckpointManager,
        event_publisher: StructuredEventPublisher,
        registry: Optional[TrendModelRegistry] = None,
    ) -> None:
        self._settings = settings
        self._checkpoint_manager = checkpoint_manager
        self._event_publisher = event_publisher
        self._registry = registry or TrendModelRegistry.from_settings(settings)

    def _build_runner(self) -> TrainingRunner:
        stages = default_training_stages(
            settings=self._settings,
            event_publisher=self._event_publisher,
            registry=self._registry,
        )
        stage_logger = JobStageLogger(
            log_dir=Path("logs/ai_model_ops"),
            artifact_dir=Path(self._settings.artifact_base_path),
        )
        return TrainingRunner(
            stages=stages,
            checkpoint_manager=self._checkpoint_manager,
            event_publisher=self._event_publisher,
            job_type="training",
            stage_logger=stage_logger,
        )

    def run(self, job_id: str, request: Mapping[str, object]) -> TrainingResult:
        """Execute a full training cycle from scratch."""

        runner = self._build_runner()
        with record_job_run("training"):
            return runner.execute(job_id, request)

    def resume(self, job_id: str, request: Mapping[str, object]) -> TrainingResult:
        """Resume training using persisted checkpoints."""

        runner = self._build_runner()
        with record_job_run("training"):
            return runner.resume_from_checkpoint(job_id, request)
