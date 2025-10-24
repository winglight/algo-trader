"""Live strategy runner extensions for predictive strategies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, MutableMapping, Optional

from src.ai_model_ops import schemas
from src.strategies.predictive_strategy import (
    PredictiveModelRepository,
    PredictiveModelState,
)
from src.strategy.base import StrategyManager

__all__ = ["PredictiveRuntimeConfig", "PredictiveLiveStrategyRunner"]


@dataclass(frozen=True)
class PredictiveRuntimeConfig:
    """Runtime configuration extracted from ``strategy_service.yml``."""

    result_channel: str
    activation_channel: str
    model_name: str
    fusion_defaults: schemas.FusionConfig


class PredictiveLiveStrategyRunner:
    """Coordinates predictive strategy dependencies and hot model updates."""

    def __init__(
        self,
        manager: StrategyManager,
        *,
        news_signal_provider=None,
        config: Optional[PredictiveRuntimeConfig] = None,
    ) -> None:
        self._manager = manager
        self._repository = PredictiveModelRepository()
        self._news_signal_provider = news_signal_provider or (lambda *args, **kwargs: tuple())
        self._config = config or PredictiveRuntimeConfig(
            result_channel="ai_model_ops.result",
            activation_channel="ai_model_ops.model.activated",
            model_name="trend_probability",
            fusion_defaults=schemas.FusionConfig(),
        )
        self._manager.set_shared_dependencies(
            predictive_model_repository=self._repository,
            news_signal_provider=self._news_signal_provider,
            predictive_fusion_defaults=self._config.fusion_defaults,
        )

    # ------------------------------------------------------------------
    @property
    def repository(self) -> PredictiveModelRepository:
        return self._repository

    @property
    def result_channel(self) -> str:
        return self._config.result_channel

    @property
    def activation_channel(self) -> str:
        return self._config.activation_channel

    @property
    def fusion_defaults(self) -> schemas.FusionConfig:
        return self._config.fusion_defaults

    @property
    def news_signal_provider(self) -> Callable[..., tuple]:
        return self._news_signal_provider

    # ------------------------------------------------------------------
    def handle_training_result(self, payload: Mapping[str, object]) -> None:
        """Process an event emitted by the AI Model Ops service."""

        status = payload.get("status")
        if status != "succeeded":
            return
        result = payload.get("result")
        if not isinstance(result, Mapping):
            return

        data_stage = _extract_stage(result, "data")
        bnn_stage = _extract_stage(result, "bnn")
        rl_stage = _extract_stage(result, "rl")
        evaluation_stage = _extract_stage(result, "evaluation")

        version = evaluation_stage.get("model_version")
        if not isinstance(version, str) or not version:
            return

        fusion_config = _build_fusion_config(data_stage, evaluation_stage, self._config.fusion_defaults)

        state = PredictiveModelState(
            version=version,
            posterior_mean=float(bnn_stage.get("posterior_mean", 0.0)),
            posterior_std=max(float(bnn_stage.get("posterior_std", 1.0)), 1e-6),
            policy_score=float(rl_stage.get("policy_score", 0.0)),
            fusion_config=fusion_config,
            metrics=_extract_numeric_metrics(evaluation_stage),
        )
        self._repository.upsert(state)

    # ------------------------------------------------------------------
    def handle_activation_event(self, payload: Mapping[str, object]) -> None:
        """Activate a predictive model version broadcast by the service."""

        version = payload.get("model_version") or payload.get("version")
        if not isinstance(version, str) or not version:
            return
        try:
            self._repository.activate(version)
        except KeyError:
            return

    # ------------------------------------------------------------------
    def update_runtime_config(self, config: PredictiveRuntimeConfig) -> None:
        """Refresh runtime configuration and re-broadcast shared dependencies."""

        if config == self._config:
            return
        self._config = config
        self._manager.set_shared_dependencies(
            predictive_model_repository=self._repository,
            predictive_fusion_defaults=self._config.fusion_defaults,
            news_signal_provider=self._news_signal_provider,
        )

    def set_news_provider(self, provider: Callable[..., tuple] | None) -> None:
        """Update the callable that yields supplemental news signals."""

        if provider is None:
            return
        self._news_signal_provider = provider
        self._manager.set_shared_dependencies(
            predictive_model_repository=self._repository,
            predictive_fusion_defaults=self._config.fusion_defaults,
            news_signal_provider=self._news_signal_provider,
        )


def _extract_stage(result: Mapping[str, object], stage: str) -> Mapping[str, object]:
    payload = result.get(stage)
    if isinstance(payload, Mapping):
        return payload
    return {}


def _build_fusion_config(
    data_stage: Mapping[str, object],
    evaluation_stage: Mapping[str, object],
    defaults: schemas.FusionConfig,
) -> schemas.FusionConfig:
    enabled = bool(data_stage.get("news_features_enabled", defaults.enable_news_features))
    strategy_value = data_stage.get("fusion_strategy") or evaluation_stage.get("fusion_strategy")
    try:
        strategy = schemas.FusionStrategy(str(strategy_value)) if strategy_value else defaults.strategy
    except ValueError:
        strategy = defaults.strategy
    weight = float(data_stage.get("news_weight", defaults.news_weight))
    confidence = float(data_stage.get("news_confidence_threshold", defaults.confidence_threshold))
    news_model_version = data_stage.get("news_model_version") or defaults.news_model_version
    config = schemas.FusionConfig(
        enable_news_features=enabled,
        strategy=strategy,
        news_weight=weight,
        confidence_threshold=confidence,
        news_model_version=news_model_version,
    )
    if not enabled:
        config = schemas.FusionConfig()
    return config


def _extract_numeric_metrics(stage: Mapping[str, object]) -> Mapping[str, float]:
    metrics: MutableMapping[str, float] = {}
    for key, value in stage.items():
        if isinstance(value, (int, float)):
            metrics[key] = float(value)
    return metrics

