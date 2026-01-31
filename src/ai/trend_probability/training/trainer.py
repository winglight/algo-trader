"""Training orchestration utilities for the trend probability workflow."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping, MutableMapping, Sequence

from src.ai_model_ops import schemas
from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher

from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit
from src.ai.trend_probability.models.bnn import BNNModel, summarise_predictions
from src.ai.trend_probability.models.config import BNNConfig, RLConfig, TrainingLoopConfig
from src.ai.trend_probability.models.rl import RLAgent
from src.ai.trend_probability.registry import TrendModelRegistry
from .evaluator import Evaluator

if TYPE_CHECKING:  # pragma: no cover - import cycle safe typing
    from src.ai_model_ops.runtime.training_runner import StageDefinition


@dataclass
class TrainerArtifacts:
    """Container storing intermediate values required across stages."""

    prepared_splits: MutableMapping[DatasetSplit, Sequence[Mapping[str, object]]]
    probabilities: Sequence[float]


class Trainer:
    """Coordinates dataset preparation, model training, RL fine-tuning and evaluation."""

    def __init__(
        self,
        *,
        dataset_manager: DatasetManager,
        event_publisher: StructuredEventPublisher,
        bnn_model: BNNModel,
        rl_agent: RLAgent,
        evaluator: Evaluator,
        loop_config: TrainingLoopConfig,
    ) -> None:
        self._dataset_manager = dataset_manager
        self._event_publisher = event_publisher
        self._bnn_model = bnn_model
        self._rl_agent = rl_agent
        self._evaluator = evaluator
        self._loop_config = loop_config
        self._artifacts = TrainerArtifacts(prepared_splits={}, probabilities=tuple())
        self._rng = random.Random(loop_config.data_seed)
        self._fusion_config = schemas.FusionConfig()

    @classmethod
    def from_settings(
        cls,
        settings: AiModelOpsSettings,
        *,
        event_publisher: StructuredEventPublisher,
        registry: TrendModelRegistry,
    ) -> "Trainer":
        dataset_manager = DatasetManager.from_settings(settings)
        # Six core numerical features are emitted by the feature extractor.
        bnn_config = BNNConfig(input_size=6)
        rl_config = RLConfig(state_size=6)
        loop_config = TrainingLoopConfig()
        bnn_model = BNNModel(bnn_config)
        rl_agent = RLAgent(rl_config)
        evaluator = Evaluator(registry, registry_settings=settings.registry)
        return cls(
            dataset_manager=dataset_manager,
            event_publisher=event_publisher,
            bnn_model=bnn_model,
            rl_agent=rl_agent,
            evaluator=evaluator,
            loop_config=loop_config,
        )

    def build_stage_definitions(self) -> Sequence[StageDefinition]:
        from src.ai_model_ops.runtime.training_runner import StageDefinition

        return (
            StageDefinition(name="data", handler=self._data_stage),
            StageDefinition(name="bnn", handler=self._bnn_stage),
            StageDefinition(name="rl", handler=self._rl_stage),
            StageDefinition(name="evaluation", handler=self._evaluation_stage),
        )

    def start_training(
        self,
        job_id: str,
        request: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> MutableMapping[str, Mapping[str, object]]:
        outputs: MutableMapping[str, Mapping[str, object]] = {}
        for stage in self.build_stage_definitions():
            outputs[stage.name] = dict(stage.handler(job_id, request, checkpoint_manager))
        return outputs

    # Stage implementations -------------------------------------------------
    def _data_stage(
        self,
        job_id: str,
        request: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        synthetic_rows = max(
            int(request.get("synthetic_rows", self._loop_config.synthetic_rows)),
            self._loop_config.minimum_rows,
        )
        train_records = self._resolve_records(request, "train_records", synthetic_rows)
        validation_records = self._resolve_records(
            request,
            "validation_records",
            max(int(synthetic_rows * self._loop_config.validation_split), self._loop_config.minimum_rows // 2),
        )

        fusion_config = self._extract_fusion_config(request)
        self._fusion_config = fusion_config

        prepared_train = self._dataset_manager.prepare_split(
            train_records, DatasetSplit.TRAIN, fusion=fusion_config
        )
        prepared_val = self._dataset_manager.prepare_split(
            validation_records, DatasetSplit.VALIDATION, fusion=fusion_config
        )
        self._artifacts.prepared_splits = {
            DatasetSplit.TRAIN: prepared_train,
            DatasetSplit.VALIDATION: prepared_val,
        }

        metrics = {
            "train_rows": len(prepared_train),
            "validation_rows": len(prepared_val),
            "fusion_strategy": fusion_config.strategy.value,
            "news_features_enabled": fusion_config.enable_news_features,
            "news_weight": fusion_config.resolved_news_weight(),
            "news_confidence_threshold": fusion_config.confidence_threshold,
        }
        self._event_publisher.publish_progress(
            job_id,
            stage="data",
            status="update",
            extra=metrics,
        )
        return metrics

    def _bnn_stage(
        self,
        job_id: str,
        request: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        train_split = self._artifacts.prepared_splits.get(DatasetSplit.TRAIN, tuple())
        val_split = self._artifacts.prepared_splits.get(DatasetSplit.VALIDATION, tuple())
        metrics = self._bnn_model.train(train_split, val_split)
        self._artifacts.probabilities = self._bnn_model.predict(train_split)

        progress_payload = dict(metrics)
        progress_payload.update(summarise_predictions(self._artifacts.probabilities))
        progress_payload["fusion_strategy"] = self._fusion_config.strategy.value
        self._event_publisher.publish_progress(
            job_id,
            stage="bnn",
            status="update",
            extra=progress_payload,
        )
        return metrics

    def _rl_stage(
        self,
        job_id: str,
        request: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        train_split = self._artifacts.prepared_splits.get(DatasetSplit.TRAIN, tuple())
        rewards = [float(row.get("return_rate", 0.0)) for row in train_split]
        metrics = self._rl_agent.improve_policy(self._artifacts.probabilities, rewards)
        metrics["fusion_strategy"] = self._fusion_config.strategy.value
        self._event_publisher.publish_progress(
            job_id,
            stage="rl",
            status="update",
            extra=metrics,
        )
        return metrics

    def _evaluation_stage(
        self,
        job_id: str,
        request: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        validation_split = self._artifacts.prepared_splits.get(DatasetSplit.VALIDATION, tuple())
        if not validation_split:
            validation_split = self._artifacts.prepared_splits.get(DatasetSplit.TRAIN, tuple())

        probabilities = self._bnn_model.predict(validation_split)
        report = self._evaluator.evaluate(probabilities, validation_split)
        version = self._evaluator.persist_report(
            job_id,
            report,
            metadata={"policy_score": self._rl_agent.state.value},
        )

        metrics = dict(report.to_mapping())
        metrics["model_version"] = version
        metrics["policy_score"] = self._rl_agent.state.value
        metrics["fusion_strategy"] = self._fusion_config.strategy.value
        self._event_publisher.publish_progress(
            job_id,
            stage="evaluation",
            status="update",
            extra=metrics,
        )
        return metrics

    # Helpers ---------------------------------------------------------------
    def _resolve_records(
        self,
        request: Mapping[str, object],
        key: str,
        fallback_rows: int,
    ) -> Sequence[Mapping[str, object]]:
        explicit = request.get(key)
        if isinstance(explicit, Sequence) and explicit:
            return list(explicit)
        return self._generate_synthetic_records(fallback_rows)

    def _extract_fusion_config(self, request: Mapping[str, object]) -> schemas.FusionConfig:
        fusion_payload = request.get("fusion")
        if isinstance(fusion_payload, schemas.FusionConfig):
            return fusion_payload
        if isinstance(fusion_payload, Mapping):
            return schemas.FusionConfig.model_validate(dict(fusion_payload))
        return schemas.FusionConfig()

    def _generate_synthetic_records(self, count: int) -> Sequence[Mapping[str, object]]:
        price = 100.0
        records = []
        for index in range(count):
            drift = self._rng.uniform(-1.5, 1.5)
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
