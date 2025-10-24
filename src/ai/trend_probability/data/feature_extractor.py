"""Feature extraction helpers for the trend probability models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, MutableMapping, Optional, Sequence

from src.ai_model_ops import schemas


@dataclass(frozen=True)
class ExtractedFeature:
    """Represents a single row of engineered features."""

    symbol: str
    interval: str
    timestamp: Optional[int]
    open: float
    high: float
    low: float
    close: float
    volume: float
    return_rate: float
    news_sentiment: float
    news_signal: Optional[str]


@dataclass(frozen=True)
class NewsSignalFeature:
    """Normalised representation of an external news sentiment signal."""

    sentiment: float
    confidence: float
    tag: Optional[str] = None
    model_version: Optional[str] = None

    @property
    def label(self) -> Optional[str]:
        return self.tag or self.model_version

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "NewsSignalFeature":
        sentiment = float(payload.get("sentiment", 0.0))
        confidence = float(payload.get("confidence", 0.0))
        tag = payload.get("tag")
        model_version = payload.get("model_version")
        if isinstance(tag, str):
            tag_value: Optional[str] = tag
        else:
            tag_value = None
        if isinstance(model_version, str):
            model_value: Optional[str] = model_version
        else:
            model_value = None
        return cls(sentiment=sentiment, confidence=confidence, tag=tag_value, model_version=model_value)


@dataclass(frozen=True)
class AggregatedNewsFeatures:
    """Container describing aggregated news features for a time window."""

    sentiment: float
    label: Optional[str]
    confidence: float


class FeatureExtractor:
    """Transforms raw market candles into model-ready features."""

    def __init__(
        self,
        *,
        sequence_length: int,
        fusion_defaults: Optional[schemas.FusionConfig] = None,
        news_signal_provider: Optional[
            Callable[[str, str, Optional[int]], Sequence[Mapping[str, object]]]
        ] = None,
    ) -> None:
        if sequence_length <= 0:
            raise ValueError("sequence_length must be greater than zero")
        self._sequence_length = sequence_length
        self._default_fusion = (
            fusion_defaults.model_copy() if fusion_defaults else schemas.FusionConfig()
        )
        self._news_signal_provider = news_signal_provider

    @property
    def sequence_length(self) -> int:
        return self._sequence_length

    def transform(
        self,
        records: Sequence[Mapping[str, object]],
        *,
        symbol: str,
        interval: str,
        fusion: Optional[schemas.FusionConfig | Mapping[str, object]] = None,
        news_signals: Optional[Mapping[int, Sequence[Mapping[str, object]]]] = None,
    ) -> Sequence[MutableMapping[str, object]]:
        """Convert raw candle data into structured feature dictionaries."""

        if not records:
            return tuple()

        fusion_config = self._resolve_fusion_config(fusion)
        limited_records = list(records)[-self._sequence_length :]
        features: list[MutableMapping[str, object]] = []
        previous_close: Optional[float] = None
        override_signals = news_signals or {}

        for record in limited_records:
            open_price = float(record.get("open", 0.0))
            high_price = float(record.get("high", open_price))
            low_price = float(record.get("low", open_price))
            close_price = float(record.get("close", open_price))
            volume = float(record.get("volume", 0.0))
            timestamp_raw = record.get("timestamp")
            timestamp = self._normalise_timestamp(timestamp_raw)

            if previous_close in (None, 0.0):
                base_return = 0.0
            else:
                base_return = (close_price - previous_close) / previous_close

            aggregated = AggregatedNewsFeatures(0.0, None, 0.0)
            if fusion_config.enable_news_features:
                aggregated = self._aggregate_news(
                    symbol,
                    interval,
                    timestamp,
                    fusion_config,
                    override_signals,
                )

            fused_return, applied_weight = self._apply_fusion(base_return, aggregated, fusion_config)
            news_label = aggregated.label or fusion_config.news_model_version

            feature_row: MutableMapping[str, object] = {
                "symbol": symbol,
                "interval": interval,
                "timestamp": timestamp_raw,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume,
                "base_return_rate": base_return,
                "return_rate": fused_return,
                "news_sentiment": aggregated.sentiment,
                "news_signal": news_label,
                "news_confidence": aggregated.confidence,
                "news_weight_applied": applied_weight,
                "news_enabled": fusion_config.enable_news_features,
                "fusion_strategy": fusion_config.strategy.value,
                "news_model_version": fusion_config.news_model_version,
            }
            features.append(feature_row)
            previous_close = close_price

        return tuple(features)

    # Internal helpers -----------------------------------------------------
    def _resolve_fusion_config(
        self, fusion: Optional[schemas.FusionConfig | Mapping[str, object]]
    ) -> schemas.FusionConfig:
        if isinstance(fusion, schemas.FusionConfig):
            return fusion
        if isinstance(fusion, Mapping):
            return schemas.FusionConfig.model_validate(dict(fusion))
        return self._default_fusion.model_copy()

    def _normalise_timestamp(self, value: object) -> Optional[int]:
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        return None

    def _aggregate_news(
        self,
        symbol: str,
        interval: str,
        timestamp: Optional[int],
        fusion_config: schemas.FusionConfig,
        overrides: Mapping[int, Sequence[Mapping[str, object]]],
    ) -> AggregatedNewsFeatures:
        signals: list[NewsSignalFeature] = []

        if timestamp is not None and timestamp in overrides:
            for payload in overrides[timestamp]:
                if isinstance(payload, Mapping):
                    signals.append(NewsSignalFeature.from_mapping(payload))

        if self._news_signal_provider is not None:
            try:
                provided = self._news_signal_provider(symbol, interval, timestamp)
            except Exception:  # pragma: no cover - defensive, provider is pluggable.
                provided = []
            for payload in provided:
                if isinstance(payload, Mapping):
                    signals.append(NewsSignalFeature.from_mapping(payload))

        filtered = [
            signal
            for signal in signals
            if signal.confidence >= fusion_config.confidence_threshold
        ]
        if not filtered:
            return AggregatedNewsFeatures(0.0, None, 0.0)

        total_confidence = sum(signal.confidence for signal in filtered)
        if total_confidence <= 0.0:
            return AggregatedNewsFeatures(0.0, None, 0.0)

        weighted = sum(signal.sentiment * signal.confidence for signal in filtered)
        sentiment = weighted / total_confidence
        dominant = max(filtered, key=lambda signal: signal.confidence)
        averaged_confidence = min(1.0, total_confidence / len(filtered))

        return AggregatedNewsFeatures(sentiment=sentiment, label=dominant.label, confidence=averaged_confidence)

    def _apply_fusion(
        self,
        base_return: float,
        aggregated: AggregatedNewsFeatures,
        fusion_config: schemas.FusionConfig,
    ) -> tuple[float, float]:
        if not fusion_config.enable_news_features:
            return base_return, 0.0

        strategy = fusion_config.strategy
        if strategy is schemas.FusionStrategy.LATE or aggregated.confidence <= 0.0:
            return base_return, 0.0

        base_weight = fusion_config.resolved_news_weight()
        if strategy is schemas.FusionStrategy.EARLY:
            weight = base_weight
        else:  # MID
            weight = min(1.0, base_weight * aggregated.confidence)

        weight = max(0.0, min(1.0, weight))
        fused = base_return * (1.0 - weight) + aggregated.sentiment * weight
        return fused, weight


__all__ = [
    "AggregatedNewsFeatures",
    "ExtractedFeature",
    "FeatureExtractor",
    "NewsSignalFeature",
]
