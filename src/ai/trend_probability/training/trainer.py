"""Training orchestration utilities for the trend probability workflow."""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, MutableMapping, Optional, Sequence

from src.ai_model_ops import schemas
from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.dataset_cache import list_cached_split_candidates
from src.ai_model_ops.dataset_registry import DatasetRegistry, DatasetDefinitionResolver
from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider, LocalDataIndexer

from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit
from ati_shared_sdk.common.predictive_models.config import BNNConfig, RLConfig, TrainingLoopConfig
from src.ai.trend_probability.registry import TrendModelRegistry
from .evaluator import Evaluator

if TYPE_CHECKING:  # pragma: no cover - import cycle safe typing
    from src.ai_model_ops.runtime.training_runner import StageDefinition
    from ati_shared_sdk.common.predictive_models.bnn import BNNModel
    from ati_shared_sdk.common.predictive_models.rl import RLAgent


@dataclass
class TrainerArtifacts:
    """Container storing intermediate values required across stages."""

    prepared_splits: MutableMapping[DatasetSplit, Sequence[Mapping[str, object]]]
    probabilities: Sequence[float]
    artifact_manifest_path: str | None = None


class Trainer:
    """Coordinates dataset preparation, model training, RL fine-tuning and evaluation."""

    def __init__(
        self,
        *,
        dataset_manager: DatasetManager,
        event_publisher: StructuredEventPublisher,
        bnn_model: "BNNModel | None",
        rl_agent: "RLAgent | None",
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
        bnn_model = None
        rl_agent = None
        from ati_shared_sdk.common.predictive_models.bnn import BNNModel
        from ati_shared_sdk.common.predictive_models.rl import RLAgent
        device_override = os.environ.get("TORCH_DEVICE")
        if device_override:
            resolved_device = device_override
        else:
            resolved_device = "cuda"
        import torch
        if resolved_device.startswith("cuda"):
            if not torch.cuda.is_available():
                raise RuntimeError("CUDA is required but not available. Install a CUDA-enabled PyTorch build.")
            capability = torch.cuda.get_device_capability(0)
            arch = f"sm_{capability[0]}{capability[1]}"
            supported_arches = torch.cuda.get_arch_list()
            if arch not in supported_arches:
                raise RuntimeError(
                    "CUDA device architecture is not supported by the current PyTorch build. "
                    "Install a PyTorch build that includes support for this GPU."
                )
        bnn_model = BNNModel(BNNConfig(**{**bnn_config.__dict__, "device": resolved_device}))
        rl_agent = RLAgent(RLConfig(**{**rl_config.__dict__, "device": resolved_device}))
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

        stages = [StageDefinition(name="data", handler=self._data_stage)]
        if self._bnn_model is not None:
            stages.append(StageDefinition(name="bnn", handler=self._bnn_stage))
        if self._rl_agent is not None:
            stages.append(StageDefinition(name="rl", handler=self._rl_stage))
        stages.append(StageDefinition(name="evaluation", handler=self._evaluation_stage))
        return tuple(stages)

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
        fusion_config = self._extract_fusion_config(request)
        self._fusion_config = fusion_config
        news_window = self._extract_news_signal_window(request)

        train_dataset_id = request.get("train_dataset_id") or request.get("trainDatasetId")
        validation_dataset_id = request.get("validation_dataset_id") or request.get("validationDatasetId")
        test_dataset_id = request.get("test_dataset_id") or request.get("testDatasetId")

        if train_dataset_id or validation_dataset_id or test_dataset_id:
            provider = HistoricalDataProvider(
                Path("data/market-data"),
                indexer=LocalDataIndexer(Path("data/market-data")),
            )
            resolver = DatasetDefinitionResolver(DatasetRegistry(), provider=provider)

            if not train_dataset_id or not validation_dataset_id:
                raise ValueError("train_dataset_id and validation_dataset_id are required for training")

            train_def, train_records = resolver.resolve(str(train_dataset_id))
            val_def, val_records = resolver.resolve(str(validation_dataset_id))
            if train_def.symbol != val_def.symbol or train_def.interval != val_def.interval:
                raise ValueError("train/validation datasets must share symbol and interval")

            prepared_train = self._dataset_manager.prepare_split(
                train_records,
                DatasetSplit.TRAIN,
                fusion=fusion_config,
                news_signal_window=news_window,
            )
            prepared_val = self._dataset_manager.prepare_split(
                val_records,
                DatasetSplit.VALIDATION,
                fusion=fusion_config,
                news_signal_window=news_window,
            )

            prepared_test: Sequence[Mapping[str, object]] = tuple()
            if test_dataset_id:
                test_def, test_records = resolver.resolve(str(test_dataset_id))
                if test_def.symbol != train_def.symbol or test_def.interval != train_def.interval:
                    raise ValueError("test dataset must share symbol and interval with train/validation")
                prepared_test = self._dataset_manager.prepare_split(
                    test_records,
                    DatasetSplit.TEST,
                    fusion=fusion_config,
                    news_signal_window=news_window,
                )

            self._artifacts.prepared_splits = {
                DatasetSplit.TRAIN: prepared_train,
                DatasetSplit.VALIDATION: prepared_val,
                DatasetSplit.TEST: prepared_test,
            }

            metrics = {
                "train_rows": len(prepared_train),
                "validation_rows": len(prepared_val),
                "test_rows": len(prepared_test),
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

        def _resolve_unique_cache_id(split: DatasetSplit) -> str:
            symbol = request.get("symbol")
            timeframe = request.get("timeframe")
            if not isinstance(symbol, str) or not symbol or not isinstance(timeframe, str) or not timeframe:
                raise ValueError("symbol and timeframe are required to resolve cached dataset splits")
            candidates = list_cached_split_candidates(
                Path(self._dataset_manager.cache_path),
                symbol=symbol,
                interval=timeframe,
                split=split.value,
            )
            if not candidates:
                raise FileNotFoundError(
                    f"cached split not found for symbol={symbol} interval={timeframe} split={split.value}"
                )
            if len(candidates) > 1:
                details = ", ".join(
                    f"{item['id']}[{item['start_at'] or 'unknown'}..{item['end_at'] or 'unknown'}]"
                    for item in candidates
                )
                raise ValueError(
                    f"multiple cached splits found for symbol={symbol} interval={timeframe} split={split.value}: {details}"
                )
            return str(candidates[0]["id"])

        # Resolve Train Split
        explicit_train = request.get("train_records")
        if explicit_train and isinstance(explicit_train, Sequence):
            train_records = list(explicit_train)
            prepared_train = self._dataset_manager.prepare_split(
                train_records,
                DatasetSplit.TRAIN,
                fusion=fusion_config,
                news_signal_window=news_window,
            )
        else:
            train_cache_id = _resolve_unique_cache_id(DatasetSplit.TRAIN)
            prepared_train = self._dataset_manager.load_cached_split(
                DatasetSplit.TRAIN,
                cache_id=train_cache_id,
            )

        # Resolve Validation Split
        explicit_val = request.get("validation_records")
        if explicit_val and isinstance(explicit_val, Sequence):
            validation_records = list(explicit_val)
            prepared_val = self._dataset_manager.prepare_split(
                validation_records,
                DatasetSplit.VALIDATION,
                fusion=fusion_config,
                news_signal_window=news_window,
            )
        else:
            validation_cache_id = _resolve_unique_cache_id(DatasetSplit.VALIDATION)
            prepared_val = self._dataset_manager.load_cached_split(
                DatasetSplit.VALIDATION,
                cache_id=validation_cache_id,
            )

        prepared_test: Sequence[Mapping[str, object]] = tuple()
        if explicit_val and isinstance(explicit_val, Sequence):
            try:
                test_cache_id = _resolve_unique_cache_id(DatasetSplit.TEST)
                prepared_test = self._dataset_manager.load_cached_split(
                    DatasetSplit.TEST,
                    cache_id=test_cache_id,
                )
            except FileNotFoundError:
                prepared_test = tuple()
        else:
            test_cache_id = _resolve_unique_cache_id(DatasetSplit.TEST)
            prepared_test = self._dataset_manager.load_cached_split(
                DatasetSplit.TEST,
                cache_id=test_cache_id,
            )

        self._artifacts.prepared_splits = {
            DatasetSplit.TRAIN: prepared_train,
            DatasetSplit.VALIDATION: prepared_val,
            DatasetSplit.TEST: prepared_test,
        }

        metrics = {
            "train_rows": len(prepared_train),
            "validation_rows": len(prepared_val),
            "test_rows": len(prepared_test),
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
        if self._bnn_model is None:
            self._artifacts.probabilities = tuple()
            return {"status": "skipped", "reason": "torch_unavailable"}
        from ati_shared_sdk.common.predictive_models.bnn import summarise_predictions
        self._apply_hyperparameters(request)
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
        if self._rl_agent is None:
            return {"status": "skipped", "reason": "torch_unavailable"}
        train_split = self._artifacts.prepared_splits.get(DatasetSplit.TRAIN, tuple())
        rewards = [float(row.get("return_rate", 0.0)) for row in train_split]
        metrics = self._rl_agent.improve_policy(self._artifacts.probabilities, rewards)
        metrics["fusion_strategy"] = self._fusion_config.strategy.value
        self._artifacts.artifact_manifest_path = self._persist_artifacts(job_id)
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
        # Prefer Test split for final evaluation, fallback to Validation
        eval_split = self._artifacts.prepared_splits.get(DatasetSplit.TEST, tuple())
        split_name = "test"
        if not eval_split:
            eval_split = self._artifacts.prepared_splits.get(DatasetSplit.VALIDATION, tuple())
            split_name = "validation"
        
        if not eval_split:
            eval_split = self._artifacts.prepared_splits.get(DatasetSplit.TRAIN, tuple())
            split_name = "train"

        probabilities = tuple()
        if self._bnn_model is not None:
            probabilities = self._bnn_model.predict(eval_split)
        report = self._evaluator.evaluate(probabilities, eval_split)
        
        # Add split info to metadata
        policy_score = 0.0
        if self._rl_agent is not None:
            policy_score = self._rl_agent.state.value
        metadata = {
            "policy_score": policy_score,
            "evaluation_split": split_name,
            "evaluation_rows": len(eval_split),
        }
        if self._artifacts.artifact_manifest_path:
            metadata["artifact_path"] = self._artifacts.artifact_manifest_path
            
        version = self._evaluator.persist_report(
            job_id,
            report,
            metadata=metadata,
        )

        metrics = dict(report.to_mapping())
        metrics["model_version"] = version
        metrics["policy_score"] = policy_score
        metrics["evaluation_split"] = split_name
        metrics["fusion_strategy"] = self._fusion_config.strategy.value
        if self._artifacts.artifact_manifest_path:
            metrics["artifact_path"] = self._artifacts.artifact_manifest_path
        self._event_publisher.publish_progress(
            job_id,
            stage="evaluation",
            status="update",
            extra=metrics,
        )
        return metrics

    def _persist_artifacts(self, job_id: str) -> str:
        artifact_root = Path(self._dataset_manager.artifact_base_path) / job_id / self._loop_config.artifact_subdir
        artifact_root.mkdir(parents=True, exist_ok=True)

        bnn_weights_path = artifact_root / "bnn_weights.pt"
        rl_weights_path = artifact_root / "rl_weights.pt"
        preprocessor_path = artifact_root / "preprocessor.json"
        feature_config_path = artifact_root / "feature_config.json"
        manifest_path = artifact_root / "artifact_manifest.json"

        self._bnn_model.save(str(bnn_weights_path))
        self._rl_agent.save(str(rl_weights_path))

        preprocessor_payload = self._bnn_model.preprocessor_state()
        preprocessor_path.write_text(json.dumps(preprocessor_payload, indent=2, ensure_ascii=False), encoding="utf-8")

        feature_payload = {
            "feature_fields": list(self._bnn_model.feature_fields),
            "input_size": self._bnn_model.input_size,
            "fusion_strategy": self._fusion_config.strategy.value,
            "news_features_enabled": self._fusion_config.enable_news_features,
        }
        feature_config_path.write_text(json.dumps(feature_payload, indent=2, ensure_ascii=False), encoding="utf-8")

        manifest_payload = {
            "bnn_weights": str(bnn_weights_path),
            "rl_weights": str(rl_weights_path),
            "preprocessor": str(preprocessor_path),
            "feature_config": str(feature_config_path),
        }
        manifest_path.write_text(json.dumps(manifest_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return str(manifest_path)

    def _apply_hyperparameters(self, request: Mapping[str, object]) -> None:
        raw_params = request.get("hyperparameters") or request.get("model_parameters") or {}
        if not isinstance(raw_params, Mapping):
            return

        bnn_available = self._bnn_model is not None
        rl_available = self._rl_agent is not None
        if not bnn_available and not rl_available:
            return

        bnn_overrides: dict[str, object] = {}
        rl_overrides: dict[str, object] = {}

        for key, value in raw_params.items():
            if key.startswith("bnn."):
                field = key.split(".", 1)[1]
                bnn_overrides[field] = value
            elif key.startswith("rl."):
                field = key.split(".", 1)[1]
                rl_overrides[field] = value
            elif bnn_available and hasattr(self._bnn_model.config, key):
                bnn_overrides[key] = value
            elif rl_available and hasattr(self._rl_agent.config, key):
                rl_overrides[key] = value

        if bnn_overrides and bnn_available:
            base = self._bnn_model.config
            coerced = {
                field: self._coerce_type(getattr(base, field), value)
                for field, value in bnn_overrides.items()
            }
            from ati_shared_sdk.common.predictive_models.bnn import BNNModel
            self._bnn_model = BNNModel(BNNConfig(**{**base.__dict__, **coerced}))

        if rl_overrides and rl_available:
            base = self._rl_agent.config
            coerced = {
                field: self._coerce_type(getattr(base, field), value)
                for field, value in rl_overrides.items()
            }
            from ati_shared_sdk.common.predictive_models.rl import RLAgent
            self._rl_agent = RLAgent(RLConfig(**{**base.__dict__, **coerced}))

    @staticmethod
    def _coerce_type(reference: object, value: object) -> object:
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

    def _extract_news_signal_window(
        self, request: Mapping[str, object]
    ) -> Optional[Mapping[str, object]]:
        payload = request.get("news_signal_window") or request.get("newsSignalWindow")
        if isinstance(payload, schemas.NewsSignalWindow):
            return payload.model_dump()
        if isinstance(payload, Mapping):
            return dict(payload)
        return None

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
